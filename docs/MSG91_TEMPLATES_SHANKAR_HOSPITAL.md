# MSG91 WhatsApp and SMS templates for HMS — Shankar Hospital

As of 2 Dec 2026. Shared copy: https://claude.ai/artifact/Dtp1twyYtzrfYFoEXJ2eGa

Register 9 WhatsApp templates and 10 SMS templates in the hospital's own MSG91 account. Every SMS template also needs a DLT registration first. HMS sends patient messages only from these approved templates, never as free text.

- **WhatsApp (9):** templates 1 to 9 below, category Utility.
- **SMS (10):** templates 1 to 9, plus template 10, the patient sign-in code (OTP).
- **Order of sending:** HMS tries WhatsApp first and falls back to SMS, so register both versions of templates 1 to 9.
- **Language:** start with English. Other languages can be added later as extra versions of the same template.

If a template is missing, HMS does not send that message and records the reason on the notification.

## Templates to register

The variables must appear in the template text in the order shown. HMS fills them in that order.

| # | HMS key | When it is sent | Variables, in order | WhatsApp | SMS |
| --- | --- | --- | --- | --- | --- |
| 1 | `appt_confirmed` | Appointment booked or confirmed | patient_name, appointment_date, appointment_time, doctor_name | Yes | Yes |
| 2 | `appt_reminder` | Day before, and 2 hours before | patient_name, appointment_date, appointment_time, doctor_name | Yes | Yes |
| 3 | `appt_rescheduled` | Appointment moved (new date and time) | patient_name, appointment_date, appointment_time, doctor_name | Yes | Yes |
| 4 | `appt_cancelled` | Appointment cancelled | patient_name, appointment_date, appointment_time, doctor_name | Yes | Yes |
| 5 | `doctor_delayed` | Doctor running late | patient_name, appointment_time, doctor_name, expected_time | Yes | Yes |
| 6 | `doctor_unavailable` | Doctor cannot attend | patient_name, appointment_date, appointment_time, doctor_name | Yes, with 3 buttons | Yes |
| 7 | `doctor_available` | Doctor disruption undone; appointment stands | patient_name, appointment_date, appointment_time, doctor_name | Yes | Yes |
| 8 | `patient_welcome` | New patient registered | patient_name, uhid | Yes | Yes |
| 9 | `prescription_ready` | Prescription finalised | WhatsApp: patient_name, doctor_name (PDF attached). SMS: patient_name, doctor_name, document_link | Yes, with PDF | Yes, with link |
| 10 | `otp` | Patient sign-in code | Uses MSG91's OTP service (##OTP##) | No | Yes |

Values HMS sends: patient first name; date as `05 Dec 2026`; time as `02:30 PM`; the doctor's full name as stored in HMS. The `hospital_name` variable is also available, but writing the hospital name into the text is simpler (see the rules section).

## Suggested wording

The wording can be changed, but keep the variables in the same order. Each template is shown in three forms: DLT, the MSG91 SMS template, and the MSG91 WhatsApp template.

1. **Appointment confirmed** (`appt_confirmed`)
   - DLT: `Dear {#var#}, your appointment at Shankar Hospital is confirmed for {#var#} at {#var#} with {#var#}.`
   - MSG91 SMS: `Dear ##var1##, your appointment at Shankar Hospital is confirmed for ##var2## at ##var3## with ##var4##.`
   - WhatsApp: `Dear {{1}}, your appointment at Shankar Hospital is confirmed for {{2}} at {{3}} with {{4}}.`
2. **Appointment reminder** (`appt_reminder`)
   - DLT: `Reminder: Dear {#var#}, your appointment at Shankar Hospital is on {#var#} at {#var#} with {#var#}.`
   - MSG91 SMS: `Reminder: Dear ##var1##, your appointment at Shankar Hospital is on ##var2## at ##var3## with ##var4##.`
   - WhatsApp: `Reminder: Dear {{1}}, your appointment at Shankar Hospital is on {{2}} at {{3}} with {{4}}.`
3. **Appointment rescheduled** (`appt_rescheduled`)
   - DLT: `Dear {#var#}, your appointment at Shankar Hospital has been moved to {#var#} at {#var#} with {#var#}.`
   - MSG91 SMS: `Dear ##var1##, your appointment at Shankar Hospital has been moved to ##var2## at ##var3## with ##var4##.`
   - WhatsApp: `Dear {{1}}, your appointment at Shankar Hospital has been moved to {{2}} at {{3}} with {{4}}.`
4. **Appointment cancelled** (`appt_cancelled`)
   - DLT: `Dear {#var#}, your appointment at Shankar Hospital on {#var#} at {#var#} with {#var#} has been cancelled.`
   - MSG91 SMS: `Dear ##var1##, your appointment at Shankar Hospital on ##var2## at ##var3## with ##var4## has been cancelled.`
   - WhatsApp: `Dear {{1}}, your appointment at Shankar Hospital on {{2}} at {{3}} with {{4}} has been cancelled.`
5. **Doctor running late** (`doctor_delayed`)
   - DLT: `Dear {#var#}, for your {#var#} appointment, {#var#} is running late. New expected time: {#var#}. Shankar Hospital`
   - MSG91 SMS: `Dear ##var1##, for your ##var2## appointment, ##var3## is running late. New expected time: ##var4##. Shankar Hospital`
   - WhatsApp: `Dear {{1}}, for your {{2}} appointment, {{3}} is running late. New expected time: {{4}}. Shankar Hospital`
6. **Doctor unavailable** (`doctor_unavailable`)
   - DLT: `Dear {#var#}, your appointment at Shankar Hospital on {#var#} at {#var#} cannot go ahead as {#var#} is unavailable. Please call us to reschedule.`
   - MSG91 SMS: `Dear ##var1##, your appointment at Shankar Hospital on ##var2## at ##var3## cannot go ahead as ##var4## is unavailable. Please call us to reschedule.`
   - WhatsApp: `Dear {{1}}, your appointment at Shankar Hospital on {{2}} at {{3}} cannot go ahead as {{4}} is unavailable. Please choose an option below.` Add 3 Quick Reply buttons in this order: **Reschedule**, **Another doctor**, **Cancel**.
7. **Appointment stands** (`doctor_available`)
   - DLT: `Dear {#var#}, your appointment at Shankar Hospital on {#var#} at {#var#} with {#var#} will go ahead as booked.`
   - MSG91 SMS: `Dear ##var1##, your appointment at Shankar Hospital on ##var2## at ##var3## with ##var4## will go ahead as booked.`
   - WhatsApp: `Dear {{1}}, your appointment at Shankar Hospital on {{2}} at {{3}} with {{4}} will go ahead as booked.`
8. **Welcome** (`patient_welcome`)
   - DLT: `Dear {#var#}, welcome to Shankar Hospital. Your patient ID (UHID) is {#var#}.`
   - MSG91 SMS: `Dear ##var1##, welcome to Shankar Hospital. Your patient ID (UHID) is ##var2##.`
   - WhatsApp: `Dear {{1}}, welcome to Shankar Hospital. Your patient ID (UHID) is {{2}}.`
9. **Prescription ready** (`prescription_ready`)
   - DLT: `Dear {#var#}, your prescription from {#var#} at Shankar Hospital is ready: {#url#}`
   - MSG91 SMS: `Dear ##var1##, your prescription from ##var2## at Shankar Hospital is ready: ##var3##`
   - WhatsApp: header type **Document**; body `Dear {{1}}, your prescription from {{2}} at Shankar Hospital is attached.` HMS attaches the PDF as prescription.pdf.
10. **Sign-in code** (`otp`, SMS only)
    - DLT: `{#var#} is your Shankar Hospital sign-in code. It is valid for 5 minutes. Do not share it with anyone.`
    - MSG91: create it under **OTP** templates, not normal SMS templates: `##OTP## is your Shankar Hospital sign-in code. It is valid for 5 minutes. Do not share it with anyone.`
    - No WhatsApp version is needed.

## Rules and DLT checklist

| Where | Placeholder style |
| --- | --- |
| DLT portal | `{#var#}` for each variable; `{#url#}` for the prescription link |
| MSG91 SMS template | `##var1##`, `##var2##`, … numbered in order |
| MSG91 OTP template | `##OTP##` |
| MSG91 WhatsApp template | `{{1}}`, `{{2}}`, … numbered in order; category Utility |

- **Hospital name:** write it into the text rather than using a variable. DLT approves fixed names more easily.
- **Variable length:** keep each `{#var#}` value under 30 characters (DLT limit).

DLT steps (SMS only):

- [ ] Register the 6-letter sender ID (header) on the DLT portal.
- [ ] Register templates 1 to 10 as content type **Service Implicit**.
- [ ] Whitelist the HMS web address used in prescription links (URL/CTA whitelisting), or template 9 SMS will be blocked.
- [ ] Create each SMS template in MSG91 with its DLT template ID and the sender ID.
- [ ] Create the 9 WhatsApp templates in MSG91 and wait for Meta approval.

## Entering approved templates in HMS

Once MSG91 approves a template, add it in HMS under **Administration → Settings → Message Templates**, one row per template and channel (WhatsApp and SMS are separate rows).

| Field in HMS | What to enter |
| --- | --- |
| Message | The HMS key from the table above, e.g. `appt_confirmed` |
| Channel | WhatsApp or SMS |
| Vendor | MSG91 |
| Language | `en` |
| MSG91 WhatsApp template name / MSG91 SMS flow ID | WhatsApp: the template name. SMS: the MSG91 template (flow) ID. OTP: the MSG91 OTP template ID |
| DLT template ID | SMS only, for reference |
| Variables | The variable names in the same order as the placeholders, e.g. `patient_name, appointment_date, appointment_time, doctor_name` |
| Quick-reply button codes | Template 6 WhatsApp only: `reschedule, other_doctor, cancel`, in that order |
| Has a document header (prescription PDF) | Template 9 WhatsApp only: ticked |

The MSG91 connection itself (Administration → Settings → Integrations) holds only the account details: the auth key and, for WhatsApp, the integrated number. Template IDs go only on Message Templates.
