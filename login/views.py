"""Sign in / sign up / forgot password / sign out for Sawanih.

Rules:
  * Anyone can sign up and use the system straight away - no administrator approval.
  * The very first account becomes the administrator (sees every user's records).
  * Every other user sees and edits only the records he/she created (see sawanih/views.py).
  * Passwords may be short (4+ characters). A "recovery word" chosen at sign-up lets a user set a new
    password himself when it is forgotten - no administrator needed.
"""
import re

from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

User = get_user_model()
USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{3,30}")
MIN_PASSWORD = 4
MAX_RECOVERY_TRIES = 5            # wrong recovery words allowed ...
RECOVERY_LOCK_SECONDS = 15 * 60   # ... per user name, then wait this long

MSG_BAD_LOGIN = "د کاروونکي نوم یا پټنوم سم نه دی."
MSG_REQUIRED = "دا ډګر اړین دی."
MSG_USERNAME = "د کاروونکي نوم ۳ تر ۳۰ توري وي (انګلیسي توري، شمېرې، . _ -)."
MSG_TAKEN = "دا د کاروونکي نوم مخکې اخیستل شوی دی."
MSG_WEAK = "پټنوم لږ تر لږه ۴ توري یا شمېرې وي."
MSG_MISMATCH = "دواړه پټنومونه یو شان نه دي."
MSG_RECOVERY_SHORT = "د بیا ترلاسه کولو کلمه لږ تر لږه ۳ توري وي."
MSG_RECOVERY_BAD = "د کاروونکي نوم یا د بیا ترلاسه کولو کلمه سمه نه ده."
MSG_RECOVERY_LOCKED = "ډېرې ناسمې هڅې وشوې. مهرباني وکړئ ۱۵ دقیقې وروسته بیا هڅه وکړئ."
MSG_RESET_DONE = "پټنوم بدل شو. اوس په نوي پټنوم ننوځئ."
MSG_NO_RECOVERY = "دې حساب لپاره د بیا ترلاسه کولو کلمه نه ده ټاکل شوې. له اداره کوونکي څخه مرسته وغواړئ."


def _next(request):
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    ok = url_has_allowed_host_and_scheme(nxt, {request.get_host()}, require_https=request.is_secure())
    return nxt if nxt and ok else ""


def _norm(word):
    """'  Kabul   City ' and 'kabul city' are the same recovery word."""
    return " ".join((word or "").split()).casefold()


# The hash of the recovery word is kept in the user's (otherwise unused) "first name" field,
# so no database migration is needed.
def _recovery_hash(user):
    return user.first_name if user.first_name.startswith(("pbkdf2_", "argon2", "bcrypt", "scrypt")) else ""


def login_user(request):
    if request.user.is_authenticated:
        return redirect(_next(request) or "sawanih:dashboard")
    error, username = "", ""
    notice = MSG_RESET_DONE if request.GET.get("reset") else ""
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is None:
            # Accounts that were waiting for approval under the old rule: a correct password now activates them.
            waiting = User.objects.filter(username__iexact=username, is_active=False).first()
            if waiting and waiting.last_login is None and waiting.check_password(password):
                waiting.is_active = True
                waiting.save(update_fields=["is_active"])
                user = waiting
        if user is not None:
            login(request, user)
            return redirect(_next(request) or "sawanih:dashboard")
        error = MSG_BAD_LOGIN
    return render(request, "authenticate/login.html",
                  {"error": error, "notice": notice, "username": username, "next": _next(request)})


def signup(request):
    if request.user.is_authenticated:
        return redirect("sawanih:dashboard")
    errors = {}
    values = {"username": ""}
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        p1, p2 = request.POST.get("password1", ""), request.POST.get("password2", "")
        word = _norm(request.POST.get("recovery", ""))
        values = {"username": username, "recovery": request.POST.get("recovery", "")}
        if not username:
            errors["username"] = MSG_REQUIRED
        elif not USERNAME_RE.fullmatch(username):
            errors["username"] = MSG_USERNAME
        elif User.objects.filter(username__iexact=username).exists():
            errors["username"] = MSG_TAKEN
        if not p1:
            errors["password1"] = MSG_REQUIRED
        elif len(p1) < MIN_PASSWORD:
            errors["password1"] = MSG_WEAK
        elif p1 != p2:
            errors["password2"] = MSG_MISMATCH
        if len(word) < 3:
            errors["recovery"] = MSG_RECOVERY_SHORT
        if not errors:
            try:
                with transaction.atomic():
                    first = not User.objects.exists()               # first account ever = administrator
                    user = User.objects.create_user(username=username, password=p1)
                    user.first_name = make_password(word)
                    if first:
                        user.is_staff = user.is_superuser = True
                    user.save()
            except IntegrityError:
                errors["username"] = MSG_TAKEN
            else:
                login(request, user)
                return redirect("sawanih:dashboard")
    first_user = not User.objects.exists()
    return render(request, "authenticate/signup.html", {"errors": errors, "values": values, "first_user": first_user})


def forgot_password(request):
    """Username + recovery word (chosen at sign-up) + new password."""
    if request.user.is_authenticated:
        return redirect("sawanih:dashboard")
    errors, values = {}, {"username": ""}
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        word = _norm(request.POST.get("recovery", ""))
        p1, p2 = request.POST.get("password1", ""), request.POST.get("password2", "")
        values = {"username": username}
        key = "recovery-tries:" + username.lower()
        tries = cache.get(key, 0)
        user = User.objects.filter(username__iexact=username).first() if username else None
        if tries >= MAX_RECOVERY_TRIES:
            errors["form"] = MSG_RECOVERY_LOCKED
        elif len(p1) < MIN_PASSWORD:
            errors["password1"] = MSG_WEAK
        elif p1 != p2:
            errors["password2"] = MSG_MISMATCH
        elif user is not None and not _recovery_hash(user):
            errors["form"] = MSG_NO_RECOVERY
        elif user is None or not word or not check_password(word, _recovery_hash(user)):
            cache.set(key, tries + 1, RECOVERY_LOCK_SECONDS)
            errors["form"] = MSG_RECOVERY_BAD
        if not errors:
            user.set_password(p1)
            user.is_active = True
            user.save(update_fields=["password", "is_active"])
            cache.delete(key)
            return redirect(reverse("login") + "?reset=1")
    return render(request, "authenticate/forgot.html", {"errors": errors, "values": values})


@require_POST
def logout_user(request):
    logout(request)
    return redirect("login")


@login_required
def home(request):
    return redirect("sawanih:dashboard")
