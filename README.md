
# 💸 Budget Buddy — Shared Web Dashboard (v3)

Adds **specific-date bills** and a **Reminders** tab with:
- **ICS calendar export** (1–12 months ahead)
- **Optional email reminders (SMTP)** with de-duplication

> Email reminders send when the app is running. For always-on delivery, deploy to Streamlit Cloud or run on a 24/7 server (Raspberry Pi, etc.).

## Run
```bash
pip install -r requirements.txt
streamlit run app.py
```

## Notes
- For weekly/biweekly bills, set the **Anchor date** as the first occurrence.
- For one-time bills, choose **Specific date**.
- The ICS export creates all upcoming occurrences for the selected horizon so your phone can handle alerts.
