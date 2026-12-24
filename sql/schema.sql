-- Run once against the SQL Server instance already on the Dev VM (port 1433) — creates a
-- separate database for THIS bot's own state, never the easyHMSAPI database itself.
IF DB_ID('WhatsAppBookingDev') IS NULL
BEGIN
    CREATE DATABASE WhatsAppBookingDev;
END
GO

USE WhatsAppBookingDev;
GO

IF OBJECT_ID('dbo.conversation_state') IS NULL
BEGIN
    CREATE TABLE dbo.conversation_state (
        phone_number NVARCHAR(20) NOT NULL PRIMARY KEY,
        current_step NVARCHAR(50) NOT NULL,
        context_json NVARCHAR(MAX) NULL,
        updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
END
GO

-- Durable backstop beyond Redis's TTL-based dedupe (app/webhook.py) — belt and suspenders
-- against a duplicate booking if a job is ever replayed after the Redis key has expired.
IF OBJECT_ID('dbo.processed_messages') IS NULL
BEGIN
    CREATE TABLE dbo.processed_messages (
        message_id NVARCHAR(100) NOT NULL PRIMARY KEY,
        processed_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
END
GO

-- Timing trail for each inbound message (no message text, no phone number). processed_at is when the bot
-- FINISHED the message; these three say when the patient sent it (Meta's own timestamp), when our webhook
-- received it, and what kind of message it was. Together they show a delayed reply (Meta retried late, a
-- queue backlog, or a slow turn) without guessing. Old rows keep NULL. Added 24 Dec 2026 after the
-- 22 Dec delayed-reply incident, where none of this was recorded.
IF COL_LENGTH('dbo.processed_messages', 'sent_at') IS NULL
BEGIN
    ALTER TABLE dbo.processed_messages ADD sent_at DATETIME2 NULL;
END
GO
IF COL_LENGTH('dbo.processed_messages', 'received_at') IS NULL
BEGIN
    ALTER TABLE dbo.processed_messages ADD received_at DATETIME2 NULL;
END
GO
IF COL_LENGTH('dbo.processed_messages', 'input_type') IS NULL
BEGIN
    ALTER TABLE dbo.processed_messages ADD input_type NVARCHAR(30) NULL;
END
GO

-- Local mirror of what this bot has asked easyHMSAPI's public API to book. Needed because
-- the public API has no phone-based lookup for guest bookings, so idempotency (don't
-- double-submit the same request on retry) has to be checked here, not against the HMS DB.
IF OBJECT_ID('dbo.pending_appointments') IS NULL
BEGIN
    CREATE TABLE dbo.pending_appointments (
        id UNIQUEIDENTIFIER NOT NULL DEFAULT NEWID() PRIMARY KEY,
        phone_number NVARCHAR(20) NOT NULL,
        preferred_date DATE NOT NULL,
        hms_appointment_id UNIQUEIDENTIFIER NULL,
        status NVARCHAR(20) NOT NULL DEFAULT 'pending',
        created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
    CREATE INDEX IX_pending_appointments_phone_date
        ON dbo.pending_appointments(phone_number, preferred_date, status);
END
GO

-- Added for: language selection, family/proxy booking, and follow-up notifications.
-- Guarded with COL_LENGTH checks (not IF OBJECT_ID, which is for whole objects) so this
-- script stays safe to re-run against a database that already has pending_appointments
-- from before these columns existed.
IF COL_LENGTH('dbo.pending_appointments', 'preferred_language') IS NULL
BEGIN
    -- 'en' / 'hi' / 'hg' — see app/i18n.py. Stored per-booking (not just in the ephemeral
    -- Redis/conversation_state context) because the follow-up scheduler reads it long after
    -- the conversation itself has ended and conversation_state has been cleared.
    ALTER TABLE dbo.pending_appointments ADD preferred_language NVARCHAR(10) NULL;
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'booking_for') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD booking_for NVARCHAR(20) NOT NULL DEFAULT 'self';
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'patient_display_name') IS NULL
BEGIN
    -- The name used ON the appointment (may be a family member's name, not the WhatsApp
    -- account holder's) — kept separately from phone_number, which stays the contact
    -- number confirmations/queue updates are sent to regardless of who the patient is.
    ALTER TABLE dbo.pending_appointments ADD patient_display_name NVARCHAR(200) NULL;
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'followup_sent_at') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD followup_sent_at DATETIME2 NULL;
END
GO

-- Latest known queue/token position per HMS appointment, updated by POST /events/token-called
-- (app/webhook.py) whenever 1HMS pushes one. Read back by db.get_appointment_by_hms_id() to
-- decide who to notify and in what language.
IF OBJECT_ID('dbo.appointment_queue_status') IS NULL
BEGIN
    -- Same type as pending_appointments.hms_appointment_id (UNIQUEIDENTIFIER) — both
    -- ultimately hold whatever easyHMSAPI's POST /public/appointments returned as
    -- appointmentId, so they need to match for the join in db.get_appointment_by_hms_id().
    CREATE TABLE dbo.appointment_queue_status (
        hms_appointment_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        current_token INT NOT NULL,
        estimated_wait_minutes INT NULL,
        updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'patient_age') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD patient_age INT NULL;
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'patient_gender') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD patient_gender NVARCHAR(10) NULL;
END
GO

IF COL_LENGTH('dbo.pending_appointments', 'patient_guardian') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD patient_guardian NVARCHAR(200) NULL;
END
GO

-- Captured at booking time from the doctor's own hospitalId (see hms_client.list_doctors /
-- list_doctors_at_hospital). Lets the hospital-QR flow's "Check Appointment Status" scope
-- results to just the hospital that was scanned, instead of every appointment this phone
-- number has ever booked through the bot anywhere. NULL for bookings made before this
-- column existed, or via paths that don't yet capture it (e.g. the doctor-specific QR) --
-- app/conversation/appointment_actions.py treats NULL as "can't rule out", not "not at this
-- hospital", so those rows still surface rather than silently vanishing from a scoped check.
IF COL_LENGTH('dbo.pending_appointments', 'hospital_id') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD hospital_id NVARCHAR(64) NULL;
END
GO

-- Not captured until now -- needed to tell "the same patient booking a genuinely different
-- appointment" (different doctor, same day) apart from "the same booking submitted twice"
-- (db.has_duplicate_appointment_details). NULL for bookings made before this column existed;
-- those rows simply never match on this column, which is the correct behaviour (nothing to
-- compare against).
IF COL_LENGTH('dbo.pending_appointments', 'doctor_id') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD doctor_id NVARCHAR(64) NULL;
END
GO

-- The doctor's display name at booking time -- scheduler.py's day-after-visit follow-up
-- needs this to say "after your visit to Dr. X" instead of a hardcoded "your doctor" (live-
-- reported: a real patient's follow-up text showed the literal placeholder). Stored as text
-- rather than resolved via doctor_id at follow-up time, same reasoning as
-- patient_display_name: cheap, and survives the doctor's HMS record changing/being removed
-- later. NULL for bookings made before this column existed -- scheduler.py falls back to the
-- old generic phrasing for those.
IF COL_LENGTH('dbo.pending_appointments', 'doctor_name') IS NULL
BEGIN
    ALTER TABLE dbo.pending_appointments ADD doctor_name NVARCHAR(200) NULL;
END
GO

-- One row per conversation session (session_id from app/conversation/language.py's _start,
-- carried through context for the session's whole lifetime) -- NOT one row per message.
-- transcript_json accumulates every inbound message (full content) and every step the bot
-- moved the patient to, via JSON_MODIFY 'append $' from conversation_logger.py -- that
-- process is the only writer, so the read-modify-write JSON append never races against
-- itself. appointment_id stays NULL until the booking actually completes; a session with no
-- appointment_id is, by definition, one the patient started and did not finish -- no separate
-- "abandoned" flag needed, and no risk of it going stale/desyncing from the real outcome.
--
-- Deliberately populated OFF the request path: app/messengers/conversation_log_queue.py just
-- LPUSHes a small job (sub-millisecond) from the inbound-message and step-transition hooks;
-- conversation_logger.py (its own process, same convention as worker.py/sender.py) is what
-- actually writes here. A patient's reply is never slowed down by a SQL Server round-trip.
IF OBJECT_ID('dbo.conversation_sessions') IS NULL
BEGIN
    CREATE TABLE dbo.conversation_sessions (
        session_id NVARCHAR(100) NOT NULL PRIMARY KEY,
        phone_number NVARCHAR(20) NOT NULL,
        started_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
        last_activity_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
        last_step NVARCHAR(50) NULL,
        appointment_id UNIQUEIDENTIFIER NULL,
        transcript_json NVARCHAR(MAX) NULL
    );
    CREATE INDEX IX_conversation_sessions_phone
        ON dbo.conversation_sessions(phone_number, last_activity_at DESC);
END
GO

-- Logger table for tracking NLU brain requests, parses, and accuracy metrics
IF OBJECT_ID('dbo.nlu_logs') IS NULL
BEGIN
    CREATE TABLE dbo.nlu_logs (
        id INT IDENTITY(1,1) PRIMARY KEY,
        phone_number NVARCHAR(20) NOT NULL,
        session_id NVARCHAR(100) NULL,
        utterance NVARCHAR(MAX) NOT NULL,
        nlu_brain NVARCHAR(50) NOT NULL,
        detected_intent NVARCHAR(100) NULL,
        confidence FLOAT NULL,
        doctor_name NVARCHAR(200) NULL,
        specialty NVARCHAR(200) NULL,
        symptom NVARCHAR(MAX) NULL,
        formatted_date NVARCHAR(20) NULL,
        routed_step NVARCHAR(50) NULL,
        is_correct BIT NULL,
        user_feedback NVARCHAR(100) NULL,
        created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
    CREATE INDEX IX_nlu_logs_phone
        ON dbo.nlu_logs(phone_number, created_at DESC);
    CREATE INDEX IX_nlu_logs_session
        ON dbo.nlu_logs(session_id);
END
GO

-- Lets a "Book Appointment" tap (e.g. after a no-active-appointment check) offer to reuse
-- the patient's last location/specialty instead of re-asking from scratch -- but only ever
-- as a one-tap CONFIRM ("still looking for X near Y?"), never silently, since a shared
-- family phone means the last search here might not even be the same person. Two separate
-- timestamp columns (not one shared updated_at, unlike conversation_state) because location
-- and specialty are written from two different places at two different times.
IF OBJECT_ID('dbo.patient_last_search') IS NULL
BEGIN
    CREATE TABLE dbo.patient_last_search (
        phone_number NVARCHAR(20) NOT NULL PRIMARY KEY,
        last_city NVARCHAR(120) NULL,
        last_location_text NVARCHAR(200) NULL,
        last_patient_lat FLOAT NULL,
        last_patient_lng FLOAT NULL,
        location_updated_at DATETIME2 NULL,
        last_specialty_category NVARCHAR(120) NULL,
        specialty_updated_at DATETIME2 NULL
    );
END
GO

-- One row per LLM gateway call (app/llm/trace_store.py), written only when LLM_CALL_LOG=1.
-- Holds timings, providers and error kinds, never message text or phone numbers, so it can be kept
-- and queried freely. `origin` is the gateway mode at the time: 'shadow' (runs beside the live path)
-- or 'on'. Grows with traffic: purge with
--   DELETE FROM dbo.llm_call_log WHERE created_at < DATEADD(day, -90, SYSUTCDATETIME());
IF OBJECT_ID('dbo.llm_call_log') IS NULL
BEGIN
    CREATE TABLE dbo.llm_call_log (
        id BIGINT IDENTITY(1,1) PRIMARY KEY,
        created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
        origin NVARCHAR(10) NOT NULL,
        task NVARCHAR(30) NOT NULL,
        ok BIT NOT NULL,
        provider NVARCHAR(50) NULL,
        model NVARCHAR(100) NULL,
        fell_back BIT NOT NULL,
        total_ms INT NOT NULL,
        attempts_json NVARCHAR(MAX) NOT NULL
    );
    CREATE INDEX IX_llm_call_log_created ON dbo.llm_call_log(created_at DESC);
END
GO

-- Read-only view for people: the timing trail of each inbound message in Indian time (IST, +5:30) with the gaps in
-- seconds. The tables keep UTC (like processed_at and the call log) so gaps are never off by 5:30; only this view
-- converts. meta_to_us_s = Meta's send time to our webhook (Meta retrying late shows up here), us_to_done_s = our
-- webhook to the bot finishing (a backlog or a slow turn shows up here). message_ref is the last 8 characters of the
-- WhatsApp message id: quote that, not message_id, because the full id carries the sender's number in encoded form.
-- Rows from before 24 Dec 2026 have no trail and show NULL.
CREATE OR ALTER VIEW dbo.v_message_timing AS
SELECT
    RIGHT(message_id, 8)                                                                  AS message_ref,
    input_type,
    CAST(sent_at      AT TIME ZONE 'UTC' AT TIME ZONE 'India Standard Time' AS DATETIME2(0)) AS sent_at_ist,
    CAST(received_at  AT TIME ZONE 'UTC' AT TIME ZONE 'India Standard Time' AS DATETIME2(0)) AS received_at_ist,
    CAST(processed_at AT TIME ZONE 'UTC' AT TIME ZONE 'India Standard Time' AS DATETIME2(0)) AS processed_at_ist,
    DATEDIFF(second, sent_at, received_at)                                                AS meta_to_us_s,
    DATEDIFF(second, received_at, processed_at)                                           AS us_to_done_s,
    DATEDIFF(second, sent_at, processed_at)                                               AS sent_to_done_s,
    message_id
FROM dbo.processed_messages;
GO
