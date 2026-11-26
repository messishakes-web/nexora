import json
import logging
import re
from decimal import Decimal, InvalidOperation
from django.utils import timezone

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response

from django.views.decorators.http import require_GET
# Added CallRecord and ParentContact to imports
from .models import Student, CallingAccount, MpesaPayment, CreditTransaction, CallRecord, ParentContact
from .mpesa import initiate_stk_push, query_stk_push_status
from .serializers import ParentContactSerializer

logger = logging.getLogger(__name__)


# STUDENT: Initiate an M-Pesa payment for calling credit
@login_required
def initiate_calling_credit_payment(request):
    """
    Start an M-Pesa STK Push for a student's calling account.
    """
    if not hasattr(request.user, "student_profile"):
        return redirect("student-login")

    student = request.user.student_profile

    if not student.is_active:
        messages.error(request, "Your student account is inactive.")
        return redirect("student-login")

    account = CallingAccount.objects.filter(
        student=student,
        is_active=True,
    ).first()

    if account is None:
        messages.error(request, "No active calling account is available.")
        return redirect("student-calling")

    if request.method != "POST":
        return render(request, "students/mpesa_payment.html")

    raw_phone = request.POST.get("phone_number", "").strip()
    raw_amount = request.POST.get("amount", "").strip()

    # Normalize Kenyan mobile numbers to 254XXXXXXXXX.
    phone = re.sub(r"\D", "", raw_phone)

    if len(phone) == 10 and phone.startswith(("07", "01")):
        phone = "254" + phone[1:]
    elif len(phone) == 9 and phone.startswith(("7", "1")):
        phone = "254" + phone
    elif len(phone) == 12 and phone.startswith("254"):
        pass
    else:
        messages.error(request, "Enter a valid Kenyan mobile number.")
        return render(request, "students/mpesa_payment.html")

    try:
        amount = Decimal(raw_amount)
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal("0")

    if (
        not amount.is_finite()
        or amount <= 0
        or amount != amount.to_integral_value()
        or amount > Decimal("150000")
    ):
        messages.error(
            request,
            "Enter a whole-number amount between KSh 1 and KSh 150,000.",
        )
        return render(request, "students/mpesa_payment.html")

    # Create a pending payment before contacting Daraja.
    payment = MpesaPayment.objects.create(
        calling_account=account,
        amount=amount,
        phone_number=phone,
        status=MpesaPayment.Status.PENDING,
    )

    try:
        result = initiate_stk_push(
            phone_number=phone,
            amount=int(amount),
            account_reference=str(payment.payment_reference),
        )

        if not isinstance(result, dict):
            raise ValueError("Unexpected Daraja response.")

    except Exception:
        logger.exception(
            "M-Pesa STK initiation failed for payment %s.",
            payment.payment_reference,
        )

        payment.result_description = (
            "Payment initiation could not be confirmed. "
            "Check the payment status before retrying."
        )
        payment.save(update_fields=["result_description", "updated_at"])

        messages.error(
            request,
            "We could not confirm the payment request. "
            "Check its status before trying again.",
        )
        return render(
            request,
            "students/mpesa_payment.html",
            {"payment": payment},
        )

    response_code = str(result.get("ResponseCode", ""))
    checkout_id = result.get("CheckoutRequestID", "")
    merchant_id = result.get("MerchantRequestID", "")

    payment.checkout_request_id = (
        checkout_id if isinstance(checkout_id, str) else ""
    )
    payment.merchant_request_id = (
        merchant_id if isinstance(merchant_id, str) else ""
    )
    payment.result_description = str(
        result.get("CustomerMessage")
        or result.get("ResponseDescription")
        or "STK Push request submitted."
    )[:255]

    if response_code and response_code != "0":
        payment.status = MpesaPayment.Status.FAILED
    elif response_code == "0" and payment.checkout_request_id:
        payment.status = MpesaPayment.Status.PENDING

    payment.save(
        update_fields=[
            "checkout_request_id",
            "merchant_request_id",
            "result_description",
            "status",
            "updated_at",
        ]
    )

    if response_code == "0" and payment.checkout_request_id:
        messages.success(
            request,
            "STK Push sent. Complete the prompt on your phone. "
            "Your balance updates after payment verification.",
        )

    elif response_code and response_code != "0":
        messages.error(
            request,
            "Daraja rejected the payment request. "
            "No calling credit has been added.",
        )

    else:
        messages.warning(
            request,
            "Daraja returned an incomplete response. "
            "Your payment remains pending and no credit has been added. "
            "Do not submit another request yet. "
            "If a checkout reference is available, check its status; "
            "otherwise contact your school administrator.",
        )

    return render(
        request,
        "students/mpesa_payment.html",
        {"payment": payment},
    )


# ADMIN: Retrieve a student's authorized parent contacts
@api_view(["GET"])
@permission_classes([IsAdminUser])
def student_parent_contacts(request, admission_number):
    student = Student.objects.filter(
        admission_number=admission_number,
        is_active=True,
    ).first()

    if student is None:
        return Response(
            {"error": "Student not found or inactive."},
            status=status.HTTP_404_NOT_FOUND,
        )

    contacts = student.parent_contacts.filter(is_authorized=True)
    serializer = ParentContactSerializer(contacts, many=True)
    return Response(serializer.data)


# STUDENT: Retrieve own authorized parent contacts
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_parent_contacts(request):
    if not hasattr(request.user, "student_profile"):
        return Response(
            {"error": "Student account required."},
            status=status.HTTP_403_FORBIDDEN,
        )

    student = request.user.student_profile

    if not student.is_active:
        return Response(
            {"error": "Student account is inactive."},
            status=status.HTTP_403_FORBIDDEN,
        )

    contacts = student.parent_contacts.filter(is_authorized=True)
    serializer = ParentContactSerializer(contacts, many=True)
    return Response(serializer.data)


# STUDENT: Verify whether a call request is allowed (Web UI)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def check_call_readiness(request):
    if not hasattr(request.user, "student_profile"):
        return Response(
            {"error": "Student account required."},
            status=status.HTTP_403_FORBIDDEN,
        )

    student = request.user.student_profile

    if not student.is_active:
        return Response(
            {"error": "Student account is inactive."},
            status=status.HTTP_403_FORBIDDEN,
        )

    contact_id = request.data.get("contact_id")

    if not contact_id:
        return Response(
            {"error": "Contact ID is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    contact = student.parent_contacts.filter(
        id=contact_id,
        is_authorized=True,
    ).first()

    if contact is None:
        return Response(
            {"error": "Contact not found or not authorized."},
            status=status.HTTP_404_NOT_FOUND,
        )

    account = CallingAccount.objects.filter(
        student=student,
        is_active=True,
    ).first()

    if account is None:
        return Response(
            {"error": "No active calling account found."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if account.balance <= 0:
        return Response(
            {"error": "Insufficient calling credit."},
            status=status.HTTP_403_FORBIDDEN,
        )

    return Response({
        "ready": True,
        "message": "Call request passed verification.",
        "contact_name": contact.full_name,
        "available_balance": str(account.balance),
    })


# TELEPHONE BOOTH: Display lockscreen
def booth_lockscreen(request):
    return render(request, "students/lockscreen.html")


# STUDENT: Display homescreen
@login_required
def student_homescreen(request):
    if not hasattr(request.user, "student_profile"):
        return redirect("student-login")

    student = request.user.student_profile

    if not student.is_active:
        return redirect("student-login")

    # Fetch the calling account balance
    account = CallingAccount.objects.filter(student=student, is_active=True).first()
    balance = account.balance if account else "0.00"

    return render(
        request,
        "students/homescreen.html",
        {"student": student, "balance": balance},
    )


# STUDENT: Display calling interface
@login_required
def student_calling(request):
    if not hasattr(request.user, "student_profile"):
        return redirect("student-login")

    student = request.user.student_profile

    if not student.is_active:
        return redirect("student-login")

    # Fetch balance
    account = CallingAccount.objects.filter(student=student, is_active=True).first()
    balance = account.balance if account else "0.00"

    # Fetch authorized parent contacts
    contacts = student.parent_contacts.filter(is_authorized=True)

    return render(
        request,
        "students/calling.html",
        {"student": student, "balance": balance, "contacts": contacts},
    )


# STUDENT: Check M-Pesa payment status
@login_required
@require_GET
def check_mpesa_payment_status(request, payment_reference):
    if not hasattr(request.user, "student_profile"):
        return JsonResponse({"error": "Student account required."}, status=403)

    student = request.user.student_profile

    payment = MpesaPayment.objects.filter(
        payment_reference=payment_reference,
        calling_account__student=student,
    ).first()

    if payment is None:
        return JsonResponse({"error": "Payment not found."}, status=404)

    if payment.status != MpesaPayment.Status.PENDING:
        return JsonResponse({
            "payment_reference": str(payment.payment_reference),
            "payment_status": payment.status,
            "message": "This payment is no longer pending.",
            "credit_applied": payment.status == MpesaPayment.Status.SUCCESS,
        })

    if not payment.checkout_request_id:
        return JsonResponse({
            "payment_reference": str(payment.payment_reference),
            "payment_status": payment.status,
            "message": "No checkout request ID is available yet. Check the payment again later.",
            "credit_applied": False,
        }, status=409)

    try:
        result = query_stk_push_status(payment.checkout_request_id)
    except (RuntimeError, ValueError):
        logger.warning("Could not query Daraja for payment %s.", payment.payment_reference)
        return JsonResponse({
            "payment_reference": str(payment.payment_reference),
            "payment_status": payment.status,
            "message": "Payment status could not be retrieved. Try again later.",
            "credit_applied": False,
        }, status=502)

    if not isinstance(result, dict):
        return JsonResponse({
            "payment_reference": str(payment.payment_reference),
            "payment_status": payment.status,
            "message": "Daraja returned an unexpected response.",
            "credit_applied": False,
        }, status=502)

    provider_result_code = result.get("ResultCode")
    provider_description = result.get("ResultDesc")

    if provider_result_code is None:
        provider_result_code = result.get("ResponseCode")

    if provider_result_code is None:
        message = "Daraja returned a response, but the payment outcome is not yet confirmed."
    elif str(provider_result_code) == "0":
        message = "Daraja returned a successful result code. Payment details must still be verified before crediting."
    else:
        message = "Daraja returned a non-success result. The payment outcome requires interpretation."

    return JsonResponse({
        "payment_reference": str(payment.payment_reference),
        "payment_status": payment.status,
        "provider_result_code": str(provider_result_code) if provider_result_code is not None else None,
        "provider_description": str(provider_description)[:255] if provider_description else "",
        "message": message,
        "credit_applied": False,
    })


# M-PESA: Receive STK callback and safely credit the account
@csrf_exempt
@require_POST
def mpesa_stk_callback(request):
    if len(request.body) > 64 * 1024:
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Payload too large"}, status=413)

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid JSON"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid payload"}, status=400)

    body = payload.get("Body")
    callback = body.get("stkCallback") if isinstance(body, dict) else None

    if not isinstance(callback, dict):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid callback structure"}, status=400)

    checkout_id = callback.get("CheckoutRequestID")
    result_code = callback.get("ResultCode")
    result_desc = callback.get("ResultDesc", "")

    if not isinstance(checkout_id, str) or not checkout_id.strip():
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Missing checkout ID"}, status=400)

    # Find the payment in our database
    try:
        payment = MpesaPayment.objects.get(checkout_request_id=checkout_id.strip())
    except MpesaPayment.DoesNotExist:
        logger.warning(f"Callback received for unknown checkout ID: {checkout_id}")
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    # 1. If the payment failed or was cancelled
    if str(result_code) != "0":
        payment.status = MpesaPayment.Status.FAILED
        payment.result_description = str(result_desc)[:255]
        payment.save(update_fields=["status", "result_description", "updated_at"])
        logger.info(f"Payment {payment.payment_reference} failed: {result_desc}")
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    # 2. If the payment was successful, extract the metadata
    metadata_items = callback.get("CallbackMetadata", {}).get("Item", [])
    metadata = {item.get("Name"): item.get("Value") for item in metadata_items if isinstance(item, dict)}
    
    receipt_number = metadata.get("MpesaReceiptNumber")
    amount_paid = metadata.get("Amount")

    if not receipt_number or not amount_paid:
        logger.error(f"Missing receipt or amount in callback for {payment.payment_reference}")
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    # 3. Double check for duplicate callbacks
    if payment.status == MpesaPayment.Status.SUCCESS:
        logger.warning(f"Duplicate callback ignored for receipt {receipt_number}")
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    # 4. Update the payment record
    payment.status = MpesaPayment.Status.SUCCESS
    payment.provider_receipt = str(receipt_number)
    payment.result_description = str(result_desc)[:255]
    payment.save(update_fields=["status", "provider_receipt", "result_description", "updated_at"])

    # 5. Add the money to the CallingAccount securely
    with transaction.atomic():
        account = payment.calling_account
        account.balance += Decimal(str(amount_paid))
        account.save()

        # 6. Create an audit trail (CreditTransaction)
        CreditTransaction.objects.create(
            account=account,
            transaction_type=CreditTransaction.TransactionType.CREDIT,
            amount=Decimal(str(amount_paid)),
            balance_after=account.balance,
            description=f"M-Pesa Top Up (Receipt: {receipt_number})",
            reference=payment.payment_reference
        )

    logger.info(f"Successfully credited {amount_paid} to {account.student.admission_number}")
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


# --- HARDWARE BOOTH API ---

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def booth_initiate_call(request):
    """
    Called by the physical booth when a student picks up the handset.
    """
    admission_number = request.data.get("admission_number")
    contact_id = request.data.get("contact_id")

    if not admission_number or not contact_id:
        return Response({"error": "Missing data"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        student = Student.objects.get(admission_number=admission_number, is_active=True)
        contact = student.parent_contacts.get(id=contact_id, is_authorized=True)
        account = CallingAccount.objects.get(student=student, is_active=True)
    except (Student.DoesNotExist, ParentContact.DoesNotExist, CallingAccount.DoesNotExist):
        return Response({"error": "Invalid student, contact, or account"}, status=status.HTTP_404_NOT_FOUND)

    # Check minimum credit
    if account.balance < Decimal("5.00"):
        return Response({"error": "Insufficient credit"}, status=status.HTTP_403_FORBIDDEN)

    # Log the call start
    call_record = CallRecord.objects.create(
        student=student,
        parent_contact=contact,
        booth_reference=request.data.get("booth_reference", "BOOTH-001"),
        started_at=timezone.now(),
        status=CallRecord.CallStatus.COMPLETED 
    )

    return Response({
        "status": "approved",
        "call_reference": str(call_record.call_reference),
        "phone_number_to_dial": contact.phone_number,
        "student_name": student.first_name,
        "contact_name": contact.full_name,
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def booth_end_call(request):
    """
    Called by the physical booth when the handset is placed back on the hook.
    Deducts the cost of the call from the student's account.
    """
    call_reference = request.data.get("call_reference")
    duration_seconds = int(request.data.get("duration_seconds", 0))

    if not call_reference:
        return Response({"error": "Missing call reference"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        call_record = CallRecord.objects.get(call_reference=call_reference)
        account = CallingAccount.objects.get(student=call_record.student, is_active=True)
    except (CallRecord.DoesNotExist, CallingAccount.DoesNotExist):
        return Response({"error": "Call or account not found"}, status=status.HTTP_404_NOT_FOUND)

    # Billing Logic: e.g., 1 KES per minute (rounded up)
    minutes = max(1, duration_seconds // 60)
    cost = Decimal(str(minutes)) * Decimal("1.00") 

    # Ensure they don't go below zero
    if cost > account.balance:
        cost = account.balance

    with transaction.atomic():
        # Deduct balance
        account.balance -= cost
        account.save()

        # Update Call Record
        call_record.duration_seconds = duration_seconds
        call_record.cost = cost
        call_record.save()

        # Create Audit Trail
        CreditTransaction.objects.create(
            account=account,
            transaction_type=CreditTransaction.TransactionType.CALL,
            amount=cost,
            balance_after=account.balance,
            description=f"Call to {call_record.parent_contact.full_name} ({minutes} mins)",
            reference=str(call_record.call_reference)
        )

    return Response({
        "status": "success",
        "cost_deducted": str(cost),
        "new_balance": str(account.balance)
    })


# STUDENT LOGIN
def student_login(request):
    if request.method == "POST":
        admission_number = request.POST.get("admission_number", "").strip()
        pin = request.POST.get("pin", "").strip()

        # Authenticate using the linked User account
        user = authenticate(
            request,
            username=admission_number,
            password=pin,
        )

        if user is not None:
            # Check if this user has a student profile linked to them
            if hasattr(user, "student_profile"):
                student = user.student_profile

                if student.is_active:
                    login(request, user)
                    return redirect("student-homescreen")
                else:
                    messages.error(request, "This student account is inactive.")
            else:
                messages.error(request, "This account is not linked to a student profile.")
        else:
            messages.error(request, "Invalid admission number or PIN.")

    return render(request, "students/login.html")