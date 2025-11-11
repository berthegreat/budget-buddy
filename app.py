
import streamlit as st
import pandas as pd
import datetime as dt
import calendar
import smtplib, ssl
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from db import (
    ensure_db, get_user_by_email, add_user, get_or_create_household, link_user_to_household,
    get_household_users, create_session_token, get_user_from_session, clear_session,
    upsert_income, get_income, delete_income,
    upsert_bill, get_bills, delete_bill, update_bill_dates,
    get_email_settings, save_email_settings, get_reminder_log, log_reminder_sent
)

from auth import hash_password, verify_password

st.set_page_config(page_title="Budget Buddy (Shared)", page_icon="💸", layout="wide")
ensure_db()

# ------------------ Auth helpers ------------------
def login_ui():
    st.subheader("Log in")
    with st.form("login"):
        email = st.text_input("Email").strip().lower()
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in")
        if submitted:
            user = get_user_by_email(email)
            if user and verify_password(password, user["password_hash"]):
                token = create_session_token(user["id"])
                st.session_state["session_token"] = token
                st.success("Logged in.")
                st.rerun()
            else:
                st.error("Invalid email or password.")

def register_ui():
    st.subheader("Create account")
    with st.form("register"):
        name = st.text_input("Your name")
        email = st.text_input("Email").strip().lower()
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Create account")
        if submitted:
            if not name or not email or not password:
                st.error("Please fill all fields.")
            elif get_user_by_email(email):
                st.error("Email already registered.")
            else:
                uid = add_user(name.strip(), email, hash_password(password))
                token = create_session_token(uid)
                st.session_state["session_token"] = token
                st.success("Account created.")
                st.rerun()

def logout_button():
    if st.button("Log out"):
        tok = st.session_state.get("session_token")
        if tok:
            clear_session(tok)
        st.session_state.pop("session_token", None)
        st.rerun()

# ------------------ Helpers ------------------
def month_bounds(d=None):
    d = d or dt.date.today()
    start = d.replace(day=1)
    end = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return start, end

def previous_month(d=None):
    d = d or dt.date.today()
    first = d.replace(day=1)
    prev_end = first - dt.timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    return prev_start, prev_end

def expand_bill_occurrences_for_range(bill, start, end):
    """Return list of (date, name, amount, category, bill_id) within [start, end].
       Uses next_due_date as anchor for weekly/biweekly. For monthly, uses due_day.
       For once, uses next_due_date.
    """
    freq = bill["frequency"]
    name = bill["name"]
    amount = float(bill["amount"])
    category = bill["category"]
    due_day = bill.get("due_day")
    next_due = pd.to_datetime(bill["next_due_date"]).date()
    bill_id = bill["id"]

    occ = []

    if freq == "monthly":
        cur = dt.date(start.year, start.month, 1)
        while cur <= end:
            last_day = calendar.monthrange(cur.year, cur.month)[1]
            day = min(max(int(due_day or 1), 1), last_day)
            d = dt.date(cur.year, cur.month, day)
            if start <= d <= end:
                occ.append((d, name, amount, category, bill_id))
            # next month
            if cur.month == 12:
                cur = dt.date(cur.year + 1, 1, 1)
            else:
                cur = dt.date(cur.year, cur.month + 1, 1)
        return occ

    if freq in ("weekly", "biweekly"):
        step = dt.timedelta(days=7 if freq=="weekly" else 14)
        d = next_due
        # move back to cover start
        while d - step >= start:
            d -= step
        # forward
        while d <= end:
            if d >= start:
                occ.append((d, name, amount, category, bill_id))
            d += step
        return occ

    if freq == "once":
        d = next_due
        if start <= d <= end:
            occ.append((d, name, amount, category, bill_id))
        return occ

    return occ

def build_calendar_dataframe(selected_month, bills_df, income_df):
    start, end = month_bounds(selected_month)
    items_by_day = {start + dt.timedelta(days=i): {"income": [], "bills": []}
                    for i in range((end - start).days + 1)}
    # paychecks
    for _, row in income_df.iterrows():
        d = pd.to_datetime(row["date"]).date()
        if start <= d <= end:
            items_by_day[d]["income"].append(float(row["amount"]))
    # bills
    for _, row in bills_df.iterrows():
        for d, name, amt, cat, _ in expand_bill_occurrences_for_range(row, start, end):
            items_by_day[d]["bills"].append({"name": name, "amount": float(amt), "category": cat})

    first_weekday, days_in_month = calendar.monthrange(start.year, start.month)
    grid = []
    week = ["" for _ in range(7)]
    day_counter = 1
    for i in range(first_weekday):
        week[i] = ""
    i = first_weekday
    while day_counter <= days_in_month:
        d = dt.date(start.year, start.month, day_counter)
        entry = items_by_day.get(d, {"income": [], "bills": []})
        inc_total = sum(entry["income"])
        bills_total = sum(b["amount"] for b in entry["bills"])
        lines = [f"{day_counter}",
                 f"+${inc_total:,.0f}" if inc_total else "",
                 f"-${bills_total:,.0f}" if bills_total else ""]
        if entry["bills"]:
            lines.append(entry["bills"][0]["name"][:10] + ("…" if len(entry["bills"][0]["name"])>10 else ""))
        week[i] = "\n".join([s for s in lines if s])
        i += 1
        if i == 7:
            grid.append(week)
            week = ["" for _ in range(7)]
            i = 0
        day_counter += 1
    if any(cell for cell in week):
        grid.append(week)

    df = pd.DataFrame(grid, columns=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"])
    return df, items_by_day

def generate_ics(household_id, bills_df, months_ahead=6):
    # Build ICS for upcoming occurrences
    today = dt.date.today()
    start = today.replace(day=1)
    # end months_ahead ahead
    end_month = start
    for _ in range(months_ahead):
        if end_month.month == 12:
            end_month = dt.date(end_month.year + 1, 1, 1)
        else:
            end_month = dt.date(end_month.year, end_month.month + 1, 1)
    end = end_month - dt.timedelta(days=1)

    occ = []
    for _, row in bills_df.iterrows():
        occ += expand_bill_occurrences_for_range(row, start, end)

    def fmt_date(d):
        return d.strftime("%Y%m%d")

    lines = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//BudgetBuddy//EN"]
    for d, name, amt, cat, bill_id in occ:
        uid = f"bill-{bill_id}-{d.isoformat()}@budgetbuddy"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTART;VALUE=DATE:{fmt_date(d)}",
            f"SUMMARY:{name} (${amt:,.2f})",
            f"DESCRIPTION:Category: {cat}\\nHousehold: {household_id}",
            "END:VEVENT"
        ]
    lines += ["END:VCALENDAR"]
    return "\r\n".join(lines)

def send_email_reminders(settings, due_items):
    try:
        host = settings["smtp_host"]
        port = int(settings["smtp_port"] or 587)
        username = settings.get("username") or ""
        password = settings.get("password") or ""
        use_tls = bool(settings.get("use_tls", 1))
        from_email = settings.get("from_email") or username
        to_emails = [e.strip() for e in (settings.get("to_emails") or "").split(",") if e.strip()]

        if not host or not to_emails:
            return False, "SMTP host and recipient emails are required."

        if use_tls:
            server = smtplib.SMTP(host, port)
            server.starttls(context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port)

        if username and password:
            server.login(username, password)

        # Build one email per recipient listing all due_items
        subject = "Budget Buddy Reminders"
        html_rows = ""
        for it in due_items:
            html_rows += f"<li><b>{it['name']}</b> — ${it['amount']:.2f} — due {it['date'].isoformat()} ({it['days_before']} days ahead)</li>"
        html = f"<p>Hi! Here are your upcoming bills:</p><ul>{html_rows}</ul><p>— Budget Buddy</p>"
        for rcpt in to_emails:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = from_email
            msg["To"] = rcpt
            msg.attach(MIMEText(html, "html"))
            server.sendmail(from_email, rcpt, msg.as_string())

        server.quit()
        return True, None
    except Exception as e:
        return False, str(e)

# ------------------ Gate ------------------
st.title("💸 Budget Buddy — Shared Web Dashboard")
token = st.session_state.get("session_token")
user = get_user_from_session(token) if token else None

if not user:
    t1, t2 = st.tabs(["Log in", "Create account"])
    with t1: login_ui()
    with t2: register_ui()
    st.stop()

st.sidebar.write(f"Signed in as **{user['name']}**  \n{user['email']}")
logout_button()

# ------------------ Household (shared workspace) ------------------
with st.sidebar.expander("Household (shared)", expanded=True):
    hh = get_or_create_household(user["id"])
    st.write("Share this code with your spouse to join the same household:")
    st.code(hh["invite_code"])
    join_code = st.text_input("Join a household by code")
    if st.button("Join"):
        if join_code.strip():
            link_user_to_household(user["id"], join_code.strip())
            st.success("Joined household. Reloading…")
            st.rerun()
        else:
            st.error("Enter a code.")

    st.caption("Members:")
    members = get_household_users(hh["id"])
    if members:
        st.write(", ".join(m["name"] for m in members))

# ------------------ Tabs ------------------
tab_dash, tab_income, tab_bills, tab_plan, tab_cal, tab_reports, tab_reminders = st.tabs(
    ["📊 Dashboard", "💰 Paychecks", "📑 Bills", "🧭 Plan & Suggestions", "📅 Calendar", "📈 Reports", "⏰ Reminders"]
)

# ------------------ Income Tab ------------------
with tab_income:
    st.subheader("Add paychecks")
    c1, c2 = st.columns(2)
    with c1:
        inc_date = st.date_input("Date", value=dt.date.today())
        inc_amount = st.number_input("Amount", min_value=0.0, step=50.0)
        inc_note = st.text_input("Note (optional)", placeholder="Pay period / source")
        if st.button("Save paycheck"):
            upsert_income(hh["id"], inc_date, inc_amount, inc_note)
            st.success("Saved.")
            st.rerun()
    with c2:
        start, end = month_bounds()
        inc_df = pd.DataFrame(get_income(hh["id"], start, end))
        if inc_df.empty:
            st.info("No income this month yet.")
        else:
            inc_df["date"] = pd.to_datetime(inc_df["date"]).dt.date
            st.dataframe(inc_df.sort_values("date", ascending=False), use_container_width=True)
            del_id = st.number_input("Delete paycheck by ID", min_value=0, step=1, value=0)
            if st.button("Delete paycheck"):
                if del_id > 0:
                    deleted = delete_income(del_id, hh["id"])
                    if deleted:
                        st.success("Deleted.")
                        st.rerun()
                    else:
                        st.error("ID not found or not in this household.")

# ------------------ Bills Tab ------------------
with tab_bills:
    st.subheader("Add bills (now supports specific dates)")
    c1, c2, c3 = st.columns(3)
    with c1:
        name = st.text_input("Bill name", placeholder="Rent, Verizon, etc.")
        amount = st.number_input("Amount", min_value=0.0, step=10.0)
    with c2:
        frequency = st.selectbox("Frequency", ["monthly", "biweekly", "weekly", "once"])
        due_day = st.number_input("Due day (1-31, for monthly)", min_value=1, max_value=31, value=1)
        anchor_date = st.date_input("Anchor date (weekly/biweekly start)", value=dt.date.today())
    with c3:
        one_time_date = st.date_input("Specific date (for 'once')", value=dt.date.today())
        category = st.selectbox("Category", ["Housing","Utilities","Debt","Savings","Groceries","Transport","Insurance","Childcare","Subscriptions","Other"])
        is_fixed = st.checkbox("Fixed bill?", True)

    if st.button("Save bill"):
        # For monthly, next_due_date is computed from due_day (in DB helper)
        # For weekly/biweekly, we store next_due_date = anchor_date
        # For once, we store next_due_date = one_time_date
        chosen_date = None
        if frequency in ("weekly","biweekly"):
            chosen_date = anchor_date
        elif frequency == "once":
            chosen_date = one_time_date

        upsert_bill(hh["id"], name, amount, frequency, int(due_day), category, bool(is_fixed))
        if chosen_date:
            update_bill_dates(hh["id"], name, chosen_date)  # set next_due_date immediately for the last-added name
        st.success("Saved")
        st.rerun()

    bills_df = pd.DataFrame(get_bills(hh["id"]))
    if bills_df.empty:
        st.info("No bills yet.")
    else:
        bills_df["next_due_date"] = pd.to_datetime(bills_df["next_due_date"]).dt.date
        st.dataframe(bills_df.sort_values("next_due_date"), use_container_width=True)
        del_id = st.number_input("Delete bill by ID", min_value=0, step=1, value=0)
        if st.button("Delete bill"):
            if del_id > 0:
                deleted = delete_bill(del_id, hh["id"])
                if deleted:
                    st.success("Deleted.")
                    st.rerun()
                else:
                    st.error("ID not found or not in this household.")

# ------------------ Plan Tab ------------------
with tab_plan:
    st.subheader("Plan & suggestions")
    start, end = month_bounds()
    inc_df = pd.DataFrame(get_income(hh["id"], start, end))
    bills_df = pd.DataFrame(get_bills(hh["id"]))

    monthly_income = inc_df["amount"].sum() if not inc_df.empty else 0.0

    def monthlyize(row):
        f = row["frequency"]
        amt = row["amount"]
        if f == "monthly":
            return amt
        if f == "biweekly":
            return amt * 26/12
        if f == "weekly":
            return amt * 52/12
        if f == "once":
            due = pd.to_datetime(row["next_due_date"]).date()
            today = dt.date.today()
            return amt if (due.year==today.year and due.month==today.month) else 0.0
        return amt

    monthly_bills = bills_df.apply(monthlyize, axis=1).sum() if not bills_df.empty else 0.0
    leftover = max(0.0, monthly_income - monthly_bills)

    c1, c2, c3 = st.columns(3)
    c1.metric("Monthly income", f"${monthly_income:,.2f}")
    c2.metric("Estimated bills", f"${monthly_bills:,.2f}")
    c3.metric("Leftover", f"${leftover:,.2f}")

    style = st.selectbox("Allocation style", ["50/30/20","Aggressive Debt Paydown","Savings First"])

    def suggest(leftover, style):
        if leftover <= 0:
            return {"Note":"No leftover this month. Trim flexible categories or schedule smaller savings/debt moves."}
        if style=="50/30/20":
            return {"Needs (extra)": 0.50*leftover, "Wants": 0.30*leftover, "Savings/Debt": 0.20*leftover}
        if style=="Aggressive Debt Paydown":
            return {"Extra debt": 0.60*leftover, "Savings": 0.20*leftover, "Flex spending": 0.20*leftover}
        if style=="Savings First":
            return {"Emergency fund": 0.40*leftover, "Investments": 0.20*leftover, "Flex spending": 0.40*leftover}
        return {"Unallocated": leftover}

    s = suggest(leftover, style)
    rows = [{"Category":k,"Suggested":v} for k,v in s.items() if k!="Note"]
    if rows:
        df = pd.DataFrame(rows)
        st.bar_chart(df.set_index("Category"))
        st.dataframe(df, use_container_width=True)
    if "Note" in s:
        st.info(s["Note"])

# ------------------ Dashboard Tab ------------------
with tab_dash:
    st.subheader("Monthly dashboard + Daily updates")
    chosen = st.date_input("Month", value=dt.date.today())
    start, end = month_bounds(chosen)
    inc_df = pd.DataFrame(get_income(hh["id"], start, end))
    bills_df = pd.DataFrame(get_bills(hh["id"]))

    monthly_income = inc_df["amount"].sum() if not inc_df.empty else 0.0

    def monthlyize(row):
        f = row["frequency"]
        amt = row["amount"]
        if f == "monthly": return amt
        if f == "biweekly": return amt * 26/12
        if f == "weekly": return amt * 52/12
        if f == "once":
            due = pd.to_datetime(row["next_due_date"]).date()
            return amt if (due.year==start.year and due.month==start.month) else 0.0
        return amt

    monthly_bills = bills_df.apply(monthlyize, axis=1).sum() if not bills_df.empty else 0.0
    leftover = max(0.0, monthly_income - monthly_bills)

    a,b,c = st.columns(3)
    a.metric("Income", f"${monthly_income:,.2f}")
    b.metric("Bills (est.)", f"${monthly_bills:,.2f}")
    c.metric("Leftover", f"${leftover:,.2f}")

    cal_df, items_by_day = build_calendar_dataframe(chosen, bills_df, inc_df)
    today = dt.date.today()
    if start <= today <= end:
        today_items = items_by_day.get(today, {"income": [], "bills": []})
        t_inc = sum(today_items["income"])
        t_bills = sum(b["amount"] for b in today_items["bills"])
        st.info(f"**Today ({today}):** +${t_inc:,.2f} income, -${t_bills:,.2f} bills")
        if today_items["bills"]:
            st.caption("Today's bills: " + ", ".join(f"{b['name']} (${b['amount']:.0f})" for b in today_items["bills"]))

    if not bills_df.empty:
        bills_df["monthly_est"] = bills_df.apply(monthlyize, axis=1)
        by_cat = bills_df.groupby("category")["monthly_est"].sum().reset_index()
        st.write("**Bills by category (estimated monthly)**")
        st.bar_chart(by_cat.set_index("category"))
        st.dataframe(by_cat, use_container_width=True)

    st.write("**This month's paychecks**")
    if inc_df.empty:
        st.info("No paychecks this month.")
    else:
        inc_df["date"] = pd.to_datetime(inc_df["date"]).dt.date
        st.dataframe(inc_df.sort_values("date", ascending=False), use_container_width=True)

    st.write("**Upcoming bill due dates**")
    if bills_df.empty:
        st.info("No bills yet.")
    else:
        show = bills_df[["id","name","amount","frequency","next_due_date","category","is_fixed"]].copy()
        show["next_due_date"] = pd.to_datetime(show["next_due_date"]).dt.date
        st.dataframe(show.sort_values("next_due_date"), use_container_width=True)

# ------------------ Calendar Tab ------------------
with tab_cal:
    st.subheader("Calendar")
    month_sel = st.date_input("Month to view", value=dt.date.today())
    start, end = month_bounds(month_sel)
    inc_df = pd.DataFrame(get_income(hh["id"], start, end))
    bills_df = pd.DataFrame(get_bills(hh["id"]))
    cal_df, items_by_day = build_calendar_dataframe(month_sel, bills_df, inc_df)

    st.markdown(f"**{calendar.month_name[start.month]} {start.year}**")
    st.dataframe(cal_df, use_container_width=True, height=350)

    day_pick = st.date_input("Inspect a specific day", value=dt.date.today())
    if start <= day_pick <= end:
        entry = items_by_day.get(day_pick, {"income": [], "bills": []})
        st.write(f"**{day_pick} details**")
        st.write(f"Income: ${sum(entry['income']):,.2f}")
        if entry["bills"]:
            bd = pd.DataFrame(entry["bills"])
            st.dataframe(bd, use_container_width=True)
        else:
            st.write("No bills on this day.")

# ------------------ Reports Tab ------------------
with tab_reports:
    st.subheader("Past month summary")
    pstart, pend = previous_month()
    inc_df = pd.DataFrame(get_income(hh["id"], pstart, pend))
    bills_df = pd.DataFrame(get_bills(hh["id"]))

    occ = []
    for _, row in bills_df.iterrows():
        occ += expand_bill_occurrences_for_range(row, pstart, pend)
    bills_occ_df = pd.DataFrame(occ, columns=["date","name","amount","category","bill_id"]) if occ else pd.DataFrame(columns=["date","name","amount","category","bill_id"])

    total_income = inc_df["amount"].sum() if not inc_df.empty else 0.0
    total_bills = bills_occ_df["amount"].sum() if not bills_occ_df.empty else 0.0
    net = total_income - total_bills

    a,b,c = st.columns(3)
    a.metric("Prev month income", f"${total_income:,.2f}")
    b.metric("Prev month bills", f"${total_bills:,.2f}")
    c.metric("Net", f"${net:,.2f}")

    st.write("**Bills by category (prev month)**")
    if bills_occ_df.empty:
        st.info("No bill occurrences last month.")
    else:
        cat = bills_occ_df.groupby("category")["amount"].sum().reset_index()
        st.bar_chart(cat.set_index("category"))
        st.dataframe(cat, use_container_width=True)

    st.write("**Daily totals (prev month)**")
    # Build daily series
    dates = pd.date_range(pstart, pend, freq="D").date
    if inc_df.empty:
        inc_df = pd.DataFrame(columns=["date","amount"])
    inc_df["date"] = pd.to_datetime(inc_df["date"]).dt.date if not inc_df.empty else inc_df.get("date")
    day_data = []
    for d in dates:
        inc = inc_df[inc_df["date"]==d]["amount"].sum() if not inc_df.empty else 0.0
        bills_sum = bills_occ_df[bills_occ_df["date"]==d]["amount"].sum() if not bills_occ_df.empty else 0.0
        day_data.append({"date": d, "income": float(inc), "bills": float(bills_sum), "net": float(inc - bills_sum)})
    daily_df = pd.DataFrame(day_data)
    st.line_chart(daily_df.set_index("date")[["income","bills","net"]])
    st.dataframe(daily_df, use_container_width=True)

# ------------------ Reminders Tab ------------------
with tab_reminders:
    st.subheader("Reminders")
    bills_df = pd.DataFrame(get_bills(hh["id"]))

    st.markdown("**Option A — Add to your phone calendar**")
    months = st.slider("Export this many months ahead", 1, 12, 6)
    if st.button("Download .ics for upcoming bills"):
        ics_text = generate_ics(hh["id"], bills_df, months_ahead=months)
        st.download_button("Save bills.ics", ics_text, file_name="bills.ics", mime="text/calendar")

    st.markdown("---")
    st.markdown("**Option B — Email reminders (requires SMTP settings)**")
    settings = get_email_settings(hh["id"]) or {}
    with st.form("smtp"):
        col1, col2 = st.columns(2)
        with col1:
            smtp_host = st.text_input("SMTP host", value=settings.get("smtp_host",""))
            smtp_port = st.number_input("SMTP port", value=int(settings.get("smtp_port",587)))
            use_tls = st.checkbox("Use STARTTLS", value=bool(settings.get("use_tls",1)))
            from_email = st.text_input("From email", value=settings.get("from_email",""))
        with col2:
            username = st.text_input("Username (optional)", value=settings.get("username",""))
            password = st.text_input("Password (optional)", value=settings.get("password",""), type="password")
            to_emails = st.text_input("Send to (comma-separated)", value=settings.get("to_emails",""))
            days_before = st.text_input("Days before to remind (comma-separated, e.g., 7,3,1)", value=settings.get("days_before_csv","7,3,1"))
        save = st.form_submit_button("Save settings")
        if save:
            save_email_settings(hh["id"], smtp_host, smtp_port, 1 if use_tls else 0, username, password, from_email, to_emails, days_before)
            st.success("Settings saved.")

    st.caption("Note: Email reminders can be sent when the app is running. For always-on reminders, deploy this app to Streamlit Cloud or a small server.")

    # Manual send
    if st.button("Send reminders for upcoming bills now"):
        settings = get_email_settings(hh["id"])
        if not settings:
            st.error("Please save SMTP settings first.")
        else:
            # Build due list for selected days_before
            try:
                days_list = [int(x.strip()) for x in (settings.get("days_before_csv","7,3,1")).split(",") if x.strip()]
            except Exception:
                days_list = [7,3,1]
            today = dt.date.today()
            window_end = today + dt.timedelta(days=max(days_list))
            occ = []
            for _, row in bills_df.iterrows():
                occ += expand_bill_occurrences_for_range(row, today, window_end)
            due_items = []
            sent_log = get_reminder_log(hh["id"])
            for d, name, amt, cat, bill_id in occ:
                delta = (d - today).days
                if delta in days_list:
                    # prevent duplicate sends for same (household,bill_id,d,delta)
                    key = (bill_id, d.isoformat(), delta)
                    if key not in sent_log:
                        due_items.append({"date": d, "name": name, "amount": amt, "category": cat, "bill_id": bill_id, "days_before": delta})
            if not due_items:
                st.info("Nothing to send right now.")
            else:
                ok, err = send_email_reminders(settings, due_items)
                if ok:
                    for it in due_items:
                        log_reminder_sent(hh["id"], it["bill_id"], it["date"], it["days_before"])
                    st.success(f"Sent {len(due_items)} reminder(s).")
                else:
                    st.error(f"Failed to send: {err}")

st.caption("Create two accounts and join the same household using the invite code in the sidebar.")
