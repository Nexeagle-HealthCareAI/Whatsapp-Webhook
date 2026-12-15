import logging
from datetime import date as date_type
from functools import lru_cache
from typing import Any

import httpx
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import settings

logger = logging.getLogger("hms_client")

_retry_network_errors = retry(
    retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=4),
    reraise=True,
)

def _is_transport_error_but_not_a_timeout(exc: BaseException) -> bool:
    # httpx.TimeoutException is itself a SUBCLASS of httpx.TransportError (confirmed against
    # httpx's own exception hierarchy) -- retry_if_exception_type(httpx.TransportError) alone
    # would still match every timeout, silently defeating the whole point of this decorator.
    # Needs the explicit isinstance exclusion below, not just a narrower exception_type tuple.
    return isinstance(exc, httpx.TransportError) and not isinstance(exc, httpx.TimeoutException)


# Same intent as _retry_network_errors, minus timeouts. A timeout is ambiguous -- 1HMS may
# have already processed the request before the timeout fired -- so blindly retrying a
# non-idempotent POST on timeout risks a duplicate side effect (e.g. a second appointment).
# A non-timeout TransportError (connection refused, DNS failure, etc.) has no such ambiguity
# -- the request provably never reached the server, so it's still safe to retry. Scoped to
# book_appointment only, the one call this reasoning actually matters for; cancel/reschedule
# are PATCH-style and naturally idempotent, so they stay on the shared decorator.
_retry_transport_errors_only = retry(
    retry=retry_if_exception(_is_transport_error_but_not_a_timeout),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=4),
    reraise=True,
)


def _is_5xx_error(exc: BaseException) -> bool:
    """A 5xx HMS response means the server never even started processing the request
    (unlike a timeout, where it's ambiguous whether it did) -- safe to retry. Live-reported:
    1HMS's own /public/doctors intermittently 503s (confirmed transient -- a manual retry
    seconds later succeeded), and this call had zero automatic retry for it, going straight
    to a "try again" message a silent retry would likely have avoided. Deliberately its OWN
    opt-in decorator, not folded into _retry_network_errors (shared by all 16 functions in
    this file, several of them POST endpoints) -- scoped only to the GET endpoints that were
    actually live-reported hitting this (list_doctors_at_hospital, get_doctor_availability --
    the latter caught the exact same 1HMS flakiness live, silently mislabelled as "no slots
    today" until _send_patient_details_flow was fixed to tell the two apart), not a blanket
    policy change made as a side effect."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500


# 5 attempts / max=8s (worst case ~7.5s of cumulative backoff) instead of the initial 3/max=4
# (~1.5s) -- live logs confirmed the original budget IS what's firing (3 real attempts, all
# hitting 5xx), it just isn't always long enough: a follow-up manual retry spaced a few more
# seconds apart succeeded every time, meaning 1HMS's outage bursts for this endpoint can run
# longer than ~1.5s. Widened only here, not on _retry_network_errors, for the same "scoped to
# the one call site this was reported against" reasoning as above.
_retry_5xx_errors = retry(
    retry=retry_if_exception(_is_5xx_error),
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
    reraise=True,
)


class HmsApiError(Exception):
    """easyHMSAPI's public API returned success:false or an HTTP error status."""


@lru_cache
def _get_client() -> httpx.AsyncClient:
    """One shared, reused connection to 1HMS for the process's whole lifetime, instead of a
    fresh TCP+TLS handshake on every single call — same lazy-singleton pattern as
    app.messengers.redis_client.get_redis(). Default timeout is 10s (matching most calls
    below); the handful of calls that need longer (booking, cancel/reschedule, check-in)
    override it per-request instead of per-client."""
    return httpx.AsyncClient(base_url=settings.hms_api_base_url, timeout=10)


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if settings.hms_api_key:
        headers["X-Api-Key"] = settings.hms_api_key
    if settings.hms_bot_service_key:
        headers["X-Bot-Service-Key"] = settings.hms_bot_service_key
    return headers


@_retry_network_errors
async def list_specialties() -> list[dict[str, Any]]:
    client = _get_client()
    response = await client.get("/public/specialties", headers=_headers())
    response.raise_for_status()
    data = response.json()
    if not data.get("success", True):
        raise HmsApiError(data.get("message") or "Failed to fetch specialties")
    return data.get("specialties", [])


@_retry_network_errors
async def list_hospitals() -> list[dict[str, Any]]:
    """Platform-wide, publicly-listed hospitals -- resolver.match_hospital_by_query fuzzy-matches
    a patient's free text against this list. There's no bulk hospital-listing endpoint elsewhere
    in this file (get_hospital_by_code is a single exact-code lookup only)."""
    client = _get_client()
    response = await client.get("/public/hospitals", headers=_headers())
    response.raise_for_status()
    data = response.json()
    if not data.get("success", True):
        raise HmsApiError(data.get("message") or "Failed to fetch hospitals")
    return data.get("hospitals", [])


@_retry_network_errors
async def list_doctors(
    specialty_category: str, page_size: int = 10, city: str | None = None, hospital_id: str | None = None
) -> list[dict[str, Any]]:
    """city narrows the search server-side. Without it this returns one page of doctors for
    the whole country, and any client-side "nearest" sort is then only sorting whatever
    arbitrary slice came back — which silently hides the genuinely nearest doctor as soon as
    a specialty has more doctors than fit on a page. `city` is matched case-insensitively
    but exactly by the API, so callers must pass a name that exists (see
    app/city_index.py) rather than raw patient text.

    hospital_id narrows to one specific hospital server-side, same "hospitalId" param
    list_doctors_at_hospital below already proves this endpoint accepts -- used by the
    15-minute hospital-QR search lock (app/conversation/__init__.py's
    _qr_locked_hospital_id) so a specialty/symptom search during that window only sees
    doctors at the scanned hospital, not the whole city/network."""
    params: dict[str, Any] = {"specialtyCategory": specialty_category, "pageSize": page_size}
    if city:
        params["city"] = city
    if hospital_id:
        params["hospitalId"] = hospital_id
    client = _get_client()
    response = await client.get("/public/doctors", params=params, headers=_headers())
    response.raise_for_status()
    data = response.json()
    if not data.get("success", True):
        raise HmsApiError(data.get("message") or "Failed to fetch doctors")
    return data.get("doctors", [])


@_retry_network_errors
@_retry_5xx_errors
async def list_doctors_at_hospital(hospital_id: str, page_size: int = 10) -> list[dict[str, Any]]:
    """Doctors at one specific hospital, no specialty filter -- used by the hospital-name-search
    flow (conversation.py's _search_hospitals_flow) once a hospital match resolves, to show what
    a patient can book there. A separate function from list_doctors rather than making
    specialty_category optional on it, so every existing list_doctors call site keeps its
    current (required-specialty) contract unchanged."""
    params: dict[str, Any] = {"hospitalId": hospital_id, "pageSize": page_size}
    client = _get_client()
    response = await client.get("/public/doctors", params=params, headers=_headers())
    response.raise_for_status()
    data = response.json()
    if not data.get("success", True):
        raise HmsApiError(data.get("message") or "Failed to fetch doctors")
    return data.get("doctors", [])


@_retry_network_errors
@_retry_5xx_errors
async def get_doctor_availability(doctor_id: str, on_date: date_type) -> dict[str, Any]:
    params = {"date": on_date.isoformat()}
    client = _get_client()
    response = await client.get(
        f"/public/doctors/{doctor_id}/availability", params=params, headers=_headers()
    )
    response.raise_for_status()
    return response.json()


@_retry_transport_errors_only
async def book_appointment(
    patient_name: str,
    patient_mobile: str,
    doctor_id: str,
    preferred_date: date_type,
    preferred_shift_label: str,
    patient_age: int | str | None = None,
    patient_gender: str | None = None,
    patient_guardian: str | None = None,
) -> dict[str, Any]:
    # PreferredTime is a .NET TimeSpan? on the wire — deliberately left unset rather than
    # risk a serialization mismatch; PreferredDate + the shift noted in Reason is enough,
    # since neither is binding anyway (see PublicBookAppointmentRequestModel — a public
    # booking never claims a real slot, front desk picks the actual time at confirm time).
    #
    # age/gender/guardian go on dedicated Patient fields (age, ageUnit, sex, guardianName),
    # not folded into the free-text Reason like an earlier version of this function did --
    # confirmed against 1HMSAPI-temp's own Patient request model and
    # AppointmentBookingHelpers.FindOrCreatePatientAsync, which persists exactly these
    # fields onto the patient record when present. That folded-into-text version was the
    # root cause of a real bug: age/gender never actually showed up on the patient record in
    # 1HMS, only buried in the appointment's free-text notes where reception never parsed it
    # back out. ageUnit is hardcoded "Y" (years) -- the WhatsApp patient-details form
    # (_looks_like_age) only ever asks for and validates an age in years.
    reason = f"WhatsApp booking — preferred {preferred_shift_label}"
    patient: dict[str, Any] = {"fullName": patient_name, "mobile": patient_mobile}
    if patient_age is not None:
        patient["age"] = patient_age
        patient["ageUnit"] = "Y"
    if patient_gender:
        patient["sex"] = patient_gender
    if patient_guardian:
        patient["guardianName"] = patient_guardian
    body = {
        "patient": patient,
        "doctorId": doctor_id,
        "preferredDate": preferred_date.isoformat(),
        "reason": reason,
    }
    # Never log the patient block (name/age/sex/guardian/mobile) -- only the non-PII booking
    # shape, so this line stays useful for debugging without becoming a PHI leak in log storage.
    logger.info(
        "Sending booking payload to HMS: doctorId=%s preferredDate=%s hasReason=%s",
        doctor_id, preferred_date.isoformat(), bool(reason),
    )
    client = _get_client()
    response = await client.post("/public/appointments", json=body, headers=_headers(), timeout=15)
    if response.status_code >= 500:
        response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise HmsApiError(data.get("message") or "Booking failed")
    return data


class AppointmentDetail(BaseModel):
    """Typed boundary for GetPublicAppointmentHandler's response -- the ONE place that knows
    HMS's actual wire field names (the `alias`es below). Every caller works with these
    stable, Pythonic names instead; if HMS ever renames a field on the wire, only the alias
    here needs to change, not every call site. Deliberately narrow (only the fields this bot
    actually uses) -- add more as real features need them, not speculatively."""

    model_config = {"populate_by_name": True}

    appointment_id: str = Field(alias="appointmentId")
    doctor_name: str = Field(alias="doctorName")
    appt_date: str = Field(alias="apptDate")
    status_code: str = Field(alias="statusCode")


@_retry_network_errors
async def get_appointment(appointment_id: str) -> AppointmentDetail | None:
    """Minimal, unauthenticated "what's the status of this appointment" lookup (see
    GetPublicAppointmentHandler) -- used to re-verify a locally-cached booked appointment is
    still live before offering it as a cancel/reschedule candidate (staff could have
    changed/cancelled it from the hospital side since this bot last touched it). Returns None
    on success:false (e.g. unknown id) -- a normal outcome here, not raised."""
    client = _get_client()
    response = await client.get(f"/public/appointments/{appointment_id}", headers=_headers())
    if response.status_code >= 500:
        response.raise_for_status()
    data = response.json()
    if not data.get("success") or not data.get("appointment"):
        return None
    return AppointmentDetail.model_validate(data["appointment"])


@_retry_network_errors
async def cancel_appointment(
    appointment_id: str, mobile: str, reason: str | None = None
) -> dict[str, Any]:
    """Cancels a real, already-booked HMS appointment (see PublicCancelAppointmentHandler).
    appointment_id (the caller must already know it -- see db.get_booked_appointments_for_phone)
    is the primary gate; mobile is cross-checked server-side against the appointment's patient
    record. Returns the raw response dict rather than raising on success:false (unlike
    book_appointment/get_hospital_by_code) -- same reasoning as resolve_checkin: the caller needs
    the API's own `message` (e.g. "already cancelled", or the generic "not found" a mobile
    mismatch also returns) to relay back to the patient, not just a pass/fail."""
    body: dict[str, Any] = {"mobile": mobile, "reason": reason}
    client = _get_client()
    response = await client.patch(
        f"/public/appointments/{appointment_id}/cancel", json=body, headers=_headers(), timeout=15
    )
    if response.status_code >= 500:
        response.raise_for_status()
    return response.json()


@_retry_network_errors
async def reschedule_appointment(
    appointment_id: str,
    mobile: str,
    to_date: date_type,
    to_time: str | None = None,
) -> dict[str, Any]:
    """Reschedules a real, already-booked HMS appointment (see
    PublicRescheduleAppointmentHandler). to_time, if given, must be "HH:MM" (24h) -- ToStartAt is
    a full .NET DateTime? on the wire, not a bare TimeSpan, so it's combined with to_date before
    sending. Same "return the raw dict, don't raise on success:false" posture as
    cancel_appointment above."""
    body: dict[str, Any] = {"mobile": mobile, "toApptDate": to_date.isoformat()}
    if to_time:
        body["toStartAt"] = f"{to_date.isoformat()}T{to_time}:00"
    client = _get_client()
    response = await client.patch(
        f"/public/appointments/{appointment_id}/reschedule", json=body, headers=_headers(), timeout=15
    )
    if response.status_code >= 500:
        response.raise_for_status()
    return response.json()


@_retry_network_errors
async def get_hospital_by_code(hospital_code: str) -> dict[str, Any]:
    """Resolves a scanned OPD QR code to a hospital. Raises HmsApiError (never returns a
    falsy/empty dict) if the code doesn't resolve — callers should treat that as "this QR
    isn't valid" rather than distinguishing 404 from other failures."""
    client = _get_client()
    response = await client.get(f"/public/hospitals/by-code/{hospital_code}", headers=_headers())
    if response.status_code == 404:
        raise HmsApiError("Hospital code not found")
    response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise HmsApiError(data.get("message") or "Hospital code not found")
    return data


async def _resolve_public_redirect(path: str, not_found_message: str) -> str:
    """Shared by the three "scan/DM a code, get a document back" resolvers below. Each hits
    a [AllowAnonymous] controller (DischargeSummaryPublicController /
    PrescriptionAttachmentPublicController / VisitSummaryPublicController) that itself
    responds with an HTTP redirect to a freshly presigned document URL on success, or a 404
    if the id/token doesn't resolve — this just reads the Location header instead of
    following it, since callers need the URL itself to hand to WhatsApp's send_document, not
    the bytes. Raises HmsApiError (never returns a falsy/empty string) on anything
    unresolved, matching get_hospital_by_code's posture."""
    client = _get_client()
    response = await client.get(path, headers=_headers(), follow_redirects=False)
    if response.status_code in (301, 302, 303, 307, 308):
        location = response.headers.get("location")
        if location:
            return location
    elif response.status_code != 404:
        response.raise_for_status()
    raise HmsApiError(not_found_message)


@_retry_network_errors
async def get_discharge_summary_url(access_token: str) -> str:
    """Resolves a "DISCHARGE <token>" code to a fresh discharge-summary document URL."""
    return await _resolve_public_redirect(
        f"/public-discharge/{access_token}", "Discharge summary not available"
    )


@_retry_network_errors
async def get_prescription_attachment_url(attachment_id: str) -> str:
    """Resolves a "RX <id>" code (InkRx/manual prescription uploads) to a fresh document URL."""
    return await _resolve_public_redirect(
        f"/public-prescription/{attachment_id}", "Prescription not available"
    )


@_retry_network_errors
async def get_visit_summary_url(appointment_id: str) -> str:
    """Resolves a "RXV <id>" code (structured EPrescriptionPad e-prescriptions) to a fresh
    document URL."""
    return await _resolve_public_redirect(
        f"/public-visit-summary/{appointment_id}", "Prescription not available"
    )


@_retry_network_errors
async def get_doctor_by_id(doctor_id: str) -> dict[str, Any]:
    """Resolves a scanned doctor QR code (DRBOOK <doctorId> -- see conversation.py) to that
    exact doctor -- deterministic, no fuzzy name matching involved, unlike the free-text
    doctor-name search path (resolver.py). Returns the same {doctorId, fullName, ...} shape
    as list_doctors' entries (both come from the same /public/doctors data). Raises
    HmsApiError if the id doesn't resolve (deleted, delisted, or never existed) -- callers
    should treat that as "this doctor isn't bookable right now"."""
    client = _get_client()
    response = await client.get(f"/public/doctors/{doctor_id}", headers=_headers())
    if response.status_code == 404:
        raise HmsApiError("Doctor not found")
    response.raise_for_status()
    data = response.json()
    if not data.get("success") or not data.get("doctor"):
        raise HmsApiError(data.get("message") or "Doctor not found")
    return data["doctor"]


@_retry_network_errors
async def resolve_checkin(
    hospital_id: str, mobile: str, latitude: float, longitude: float
) -> dict[str, Any]:
    """Walk-in check-in: resolves "this phone number's appointment today at this hospital"
    without the caller needing to already know an AppointmentId. Geofence-gated server-side
    (see ResolveCheckInHandler) — never a bare mobile lookup. success:false with a
    `candidates` list means more than one appointment matched; the caller must disambiguate
    and then call issue_queue_token() for the chosen one, same as a regular success:false
    with no candidates means "too far" or "nothing found today" (see `message`)."""
    body = {"hospitalId": hospital_id, "mobile": mobile, "latitude": latitude, "longitude": longitude}
    client = _get_client()
    response = await client.post("/public/checkin/resolve", json=body, headers=_headers(), timeout=15)
    if response.status_code >= 500:
        response.raise_for_status()
    return response.json()


@_retry_network_errors
async def issue_queue_token(appointment_id: str, latitude: float, longitude: float) -> dict[str, Any]:
    """Same endpoint Phase 1 built for the direct-AppointmentId check-in path — reused here
    once the patient has disambiguated which of several today's appointments they meant
    (see resolve_checkin's `candidates` case)."""
    body = {"appointmentId": appointment_id, "latitude": latitude, "longitude": longitude}
    client = _get_client()
    response = await client.post("/public/tokens", json=body, headers=_headers(), timeout=15)
    if response.status_code >= 500:
        response.raise_for_status()
    return response.json()


async def record_lead(
    *,
    hospital_id: str,
    doctor_id: str | None = None,
    lead_type: str,
    search_query: str | None = None,
    mobile: str | None = None,
    patient_name: str | None = None,
) -> None:
    """Best-effort hospital-scoped marketing-lead beacon for the Lead Generation page
    (easyHMSWeb) -- see /public/leads (RecordLeadHandler). Deliberately the one function in
    this module that does NOT propagate HmsApiError or retry on failure: every call site is a
    side effect logged alongside an already-in-progress conversation flow (a doctor/hospital
    search or booking), and a lead-logging hiccup must never interrupt that flow. Swallows and
    logs everything internally instead."""
    try:
        body = {
            "hospitalId": hospital_id,
            "doctorId": doctor_id,
            "source": "WhatsApp",
            "leadType": lead_type,
            "searchQuery": search_query,
            "mobile": mobile,
            "patientName": patient_name,
        }
        client = _get_client()
        await client.post("/public/leads", json=body, headers=_headers())
    except Exception:
        logger.warning("Failed to record lead (%s) for hospital %s", lead_type, hospital_id, exc_info=True)
