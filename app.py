import html
import re
import sqlite3
from datetime import datetime
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

# ==========================================
# KONFIGURASI HALAMAN & DATABASE
# ==========================================
st.set_page_config(
    page_title="JLC Member Verification Portal",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded",
)

DB_PATH = "jlc_members.db"
ADMIN_PIN = st.secrets.get("ADMIN_PIN", "1234")              # PIN untuk Admin Loket
KOORDINATOR_PIN = st.secrets.get("KOORDINATOR_PIN", "9999")  # PIN khusus Koordinator


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS members (
            card_no TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            email TEXT,
            updated_at TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_full_name ON members(full_name)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_email ON members(email)")
    conn.commit()
    conn.close()


# ==========================================
# FUNGSI NORMALISASI & AUTO-CLEANING
# ==========================================
def normalize_email(val) -> str:
    """Membersihkan karakter tab tersembunyi (\t@), spasi, dan mengubah ke huruf kecil"""
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip().lower()
    s = re.sub(r"^[\t\s@]+", "", s)
    s = s.replace(" ", "")
    return s


def clean_text(val) -> str:
    """Membersihkan karakter korup non-ASCII (seperti ¿¿¿¿) dan spasi ganda"""
    if val is None or pd.isna(val):
        return ""
    s = str(val).replace("¿", "").strip()
    s = re.sub(r"^[\t\s]+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


def normalize_name_query(val) -> str:
    """Menstandarkan input pencarian nama menjadi huruf kapital bersih"""
    return clean_text(val).upper()


def normalize_card_no(val) -> str:
    """Memastikan format Card No seragam diawali #"""
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if not s:
        return ""
    return s if s.startswith("#") else f"#{s}"


def mask_email(email: str) -> str:
    """Menyamarkan sebagian email untuk privasi layar loket"""
    if not email or "@" not in email:
        return email or "-"
    user, domain = email.split("@", 1)
    if len(user) <= 2:
        return f"{user[0]}***@{domain}"
    return f"{user[:2]}***{user[-1]}@{domain}"


MIN_NAME_CHARS = 1
MAX_RESULTS = 20


def escape_like(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def email_search_clause(query: str):
    if "@" in query:
        return "(email = ?)", [query]
    escaped = escape_like(query)
    return "(email LIKE ? ESCAPE '\\')", [f"{escaped}@%"]


def name_matches(row_name: str, query: str) -> bool:
    if not query or not row_name:
        return False
    return query in row_name.upper()


def email_matches(row_email: str, query: str) -> bool:
    if not query or not row_email:
        return False
    if "@" in query:
        return row_email == query
    return row_email.split("@", 1)[0] == query


def matches_db_query(df: pd.DataFrame, query: str) -> pd.DataFrame:
    """Memfilter dataframe: prioritaskan yang berawalan kata kunci di urutan atas, lalu yang mengandung kata kunci."""
    q = query.strip().upper()
    if not q:
        return df

    names = df["full_name"].fillna("").str.upper()
    cards = df["card_no"].fillna("").str.upper()
    emails = df["email"].fillna("").str.upper()
    email_users = emails.str.split("@").str[0]

    q_card = q if q.startswith("#") else f"#{q}"
    match_prefix = (
        names.str.startswith(q)
        | email_users.str.startswith(q)
        | cards.str.startswith(q)
        | cards.str.startswith(q_card)
    )

    match_contains = (
        names.str.contains(q, regex=False)
        | email_users.str.contains(q, regex=False)
        | cards.str.contains(q, regex=False)
    )

    combined_mask = match_prefix | match_contains
    scored = df[combined_mask].copy()
    scored["_rank"] = match_prefix[combined_mask].astype(int)

    return scored.sort_values(by=["_rank", "full_name"], ascending=[False, True]).drop(columns=["_rank"])


def process_uploaded_csv(uploaded_file):
    df = None
    used_encoding = "utf-8"

    for enc in ["utf-8", "cp1252", "latin1"]:
        try:
            uploaded_file.seek(0)
            df = pd.read_csv(uploaded_file, dtype=str, encoding=enc)
            used_encoding = enc
            break
        except UnicodeDecodeError:
            continue

    if df is None:
        raise ValueError("Gagal membaca encoding file CSV. Pastikan file tidak rusak.")

    required_cols = {"Card No", "Name"}
    if not required_cols.issubset(set(df.columns)):
        raise ValueError(f"Kolom wajib tidak ditemukan. Pastikan ada kolom: {', '.join(required_cols)}")

    cleaned_rows = []
    stats = {
        "total_raw": len(df),
        "valid_email": 0,
        "invalid_email": 0,
    }

    for _, row in df.iterrows():
        card_no = normalize_card_no(row.get("Card No"))
        if not card_no:
            continue

        full_name = clean_text(row.get("Name")).upper() or "MEMBER JLC"
        email = normalize_email(row.get("Email Address"))

        if "@" in email and "." in email:
            stats["valid_email"] += 1
        else:
            stats["invalid_email"] += 1

        cleaned_rows.append({
            "card_no": card_no,
            "full_name": full_name,
            "email": email,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        })

    clean_df = pd.DataFrame(cleaned_rows).drop_duplicates(subset=["card_no"], keep="last")
    return clean_df, used_encoding, stats


def upsert_members(clean_df: pd.DataFrame) -> int:
    conn = get_connection()
    cur = conn.cursor()
    cols = ["card_no", "full_name", "email", "updated_at"]
    records = clean_df[cols].to_records(index=False)
    sql = """
        INSERT INTO members (
            card_no, full_name, email, updated_at
        ) VALUES (?, ?, ?, ?)
        ON CONFLICT(card_no) DO UPDATE SET
            full_name = excluded.full_name,
            email = excluded.email,
            updated_at = excluded.updated_at
    """
    cur.executemany(sql, list(records))
    conn.commit()
    count = len(clean_df)
    conn.close()
    return count


def enable_instant_typing():
    """Membuat st.text_input otomatis mengirim hasil saat mengetik tanpa perlu tekan Enter."""
    components.html(
        """
        <script>
        const doc = window.parent.document;
        function attachLiveSearch() {
            const inputs = doc.querySelectorAll('input[type="text"]');
            inputs.forEach((inp) => {
                if (inp.dataset.liveAttached) return;
                inp.dataset.liveAttached = "true";
                let timer = null;
                inp.addEventListener("input", () => {
                    clearTimeout(timer);
                    timer = setTimeout(() => {
                        const enterEvt = new KeyboardEvent("keydown", {
                            bubbles: true,
                            cancelable: true,
                            key: "Enter",
                            code: "Enter",
                            keyCode: 13,
                            which: 13
                        });
                        inp.dispatchEvent(enterEvt);
                    }, 300);
                });
            });
        }
        attachLiveSearch();
        new MutationObserver(attachLiveSearch).observe(doc.body, { childList: true, subtree: true });
        </script>
        """,
        height=0,
        width=0,
    )


# ==========================================
# TEMA & STYLING (CSS)
# ==========================================
APP_CSS = """
<style>
:root{
  --primary:#1D4ED8; --primary-dark:#1E3A8A; --primary-soft:#E8EFFF;
  --accent:#E11D2E;
  --bg:#F4F6FB; --card:#FFFFFF; --border:#E3E8F2; --muted:#6B7280; --text:#1F2937;
  --ok:#15803D; --ok-soft:#E7F6EC; --warn:#B45309; --warn-soft:#FEF3DC;
  --err:#B91C1C; --err-soft:#FDECEC;
}

.stApp{background:linear-gradient(180deg,#F4F6FB 0%,#EEF2FA 100%);}
#MainMenu, footer, [data-testid="stDeployButton"]{visibility:hidden;}
header[data-testid="stHeader"]{background:transparent;}
.block-container{padding-top:2.2rem;padding-bottom:3.5rem;max-width:1080px;}
h1,h2,h3{letter-spacing:-0.01em;color:var(--text);}
p, li, label{line-height:1.55;}

.page-header{display:flex;align-items:center;gap:16px;margin:0 0 1.4rem 0;}
.ph-icon{width:54px;height:54px;border-radius:16px;background:var(--primary-soft);
  display:flex;align-items:center;justify-content:center;font-size:1.65rem;flex:0 0 54px;}
.ph-title{font-size:1.7rem;font-weight:750;color:var(--text);line-height:1.2;margin:0;}
.ph-sub{color:var(--muted);font-size:.98rem;margin:.2rem 0 0 0;}

[data-testid="stSidebar"]{background:#FFFFFF;border-right:1px solid var(--border);}
[data-testid="stSidebar"] .block-container, [data-testid="stSidebarUserContent"]{padding-top:1.2rem;}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:.2rem;}
.brand-logo{width:44px;height:44px;border-radius:13px;flex:0 0 44px;
  background:linear-gradient(135deg,var(--primary) 0%,var(--primary-dark) 100%);
  color:#fff;font-weight:800;font-size:1.2rem;display:flex;align-items:center;justify-content:center;
  box-shadow:0 4px 10px rgba(29,78,216,.28);position:relative;}
.brand-logo::after{content:"";position:absolute;right:-3px;bottom:-3px;width:13px;height:13px;
  background:var(--accent);border-radius:50%;border:2px solid #fff;}
.brand-name{font-weight:750;font-size:1.05rem;color:var(--text);line-height:1.2;}
.brand-sub{font-size:.78rem;color:var(--muted);line-height:1.3;}
.role-badge{display:inline-block;margin-top:.5rem;padding:4px 10px;border-radius:8px;font-size:.78rem;font-weight:700;}
.role-badge.koor{background:var(--primary-soft);color:var(--primary);}
.role-badge.admin{background:#EEF1F6;color:#374151;}
.side-label{font-size:.72rem;font-weight:700;letter-spacing:.08em;color:#9AA3B2;margin:1.3rem 0 .4rem .3rem;}

[data-testid="stSidebar"] div[role="radiogroup"]{gap:.3rem;}
[data-testid="stSidebar"] div[role="radiogroup"] > label{
  width:100%;padding:.72rem .9rem;border-radius:11px;cursor:pointer;
  border:1px solid transparent;transition:background .15s,border-color .15s;}
[data-testid="stSidebar"] div[role="radiogroup"] > label:hover{background:#F1F5FF;}
[data-testid="stSidebar"] div[role="radiogroup"] > label > div:first-child:not(:has([data-testid="stMarkdownContainer"])){display:none;}
[data-testid="stSidebar"] div[role="radiogroup"] > label:has(input:checked){
  background:var(--primary-soft);border-color:#C9D8FF;}
[data-testid="stSidebar"] div[role="radiogroup"] > label:has(input:checked) p{
  color:var(--primary);font-weight:700;}
[data-testid="stSidebar"] div[role="radiogroup"] p{font-size:.97rem;}

.stat-card{background:linear-gradient(135deg,var(--primary) 0%,var(--primary-dark) 100%);
  color:#fff;border-radius:14px;padding:1rem 1.1rem;margin:.3rem 0 1rem 0;}
.stat-card .sc-label{font-size:.78rem;opacity:.85;}
.stat-card .sc-value{font-size:1.9rem;font-weight:800;line-height:1.15;margin-top:.15rem;}
.privacy-on{background:var(--warn-soft);color:var(--warn);border-radius:10px;
  padding:.5rem .75rem;font-size:.82rem;font-weight:600;margin:.4rem 0 .2rem 0;}

[data-testid="stTextInput"] label p, [data-testid="stFileUploader"] label p{font-weight:600;font-size:.92rem;color:var(--text);}
[data-testid="stTextInput"] [data-baseweb="input"]{
  border-radius:11px;border:1.5px solid #D5DBE7;background:#fff;transition:border-color .15s,box-shadow .15s;}
[data-testid="stTextInput"] [data-baseweb="input"]:focus-within{
  border-color:var(--primary);box-shadow:0 0 0 3px rgba(29,78,216,.15);}
[data-testid="stTextInput"] input{font-size:1.02rem;padding:.72rem .9rem;}

.stButton > button, .stFormSubmitButton > button, .stDownloadButton > button{
  width:100%;min-height:2.9rem;border-radius:11px;font-weight:650;font-size:.98rem;
  transition:transform .08s,box-shadow .15s,background .15s;}
.stDownloadButton > button{width:auto;padding:0 1.4rem;}
.stButton > button:hover, .stFormSubmitButton > button:hover, .stDownloadButton > button:hover{
  box-shadow:0 4px 12px rgba(29,78,216,.18);}
.stButton > button:active, .stFormSubmitButton > button:active{transform:translateY(1px);}

[data-testid="stForm"]{background:var(--card);border:1px solid var(--border);border-radius:16px;
  padding:1.4rem 1.5rem;box-shadow:0 1px 3px rgba(16,24,40,.05);}
[data-testid="stVerticalBlockBorderWrapper"]:has(> div > [data-testid="stVerticalBlock"] .member-head){
  background:var(--card);border-radius:18px;border-color:var(--border);
  box-shadow:0 2px 8px rgba(16,24,40,.06);padding:.4rem .6rem;}
[data-testid="stMetric"]{background:var(--card);border:1px solid var(--border);
  border-radius:14px;padding:1rem 1.15rem;box-shadow:0 1px 3px rgba(16,24,40,.04);}
[data-testid="stMetricLabel"] p{color:var(--muted);font-size:.85rem;}
[data-testid="stMetricValue"]{font-weight:750;color:var(--primary-dark);}
[data-testid="stExpander"]{border-radius:12px;border:1px solid var(--border);background:#FAFBFE;}
[data-testid="stAlert"]{border-radius:12px;}
[data-testid="stDataFrame"]{border:1px solid var(--border);border-radius:12px;overflow:hidden;}
[data-testid="stFileUploaderDropzone"]{background:#fff;border:2px dashed #BFCDEE;border-radius:14px;padding:1.4rem;}
[data-testid="stFileUploaderDropzone"]:hover{border-color:var(--primary);background:#F7FAFF;}
hr{border-color:var(--border) !important;}

.member-head{display:flex;align-items:center;gap:14px;margin:.3rem 0 .6rem 0;}
.avatar{width:52px;height:52px;flex:0 0 52px;border-radius:50%;background:var(--primary-soft);
  color:var(--primary);font-weight:800;font-size:1.1rem;display:flex;align-items:center;justify-content:center;}
.member-name{font-size:1.3rem;font-weight:750;color:var(--text);line-height:1.25;}
.pill-row{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;}
.pill{display:inline-block;padding:3px 11px;border-radius:999px;font-size:.78rem;font-weight:650;}
.pill.green{background:var(--ok-soft);color:var(--ok);}
.pill.amber{background:var(--warn-soft);color:var(--warn);}
.pill.blue{background:var(--primary-soft);color:var(--primary);}
.info-row{display:flex;gap:14px;padding:.62rem 0;border-bottom:1px solid #EFF2F8;}
.info-row:last-child{border-bottom:none;}
.info-label{width:112px;flex:0 0 112px;color:var(--muted);font-size:.86rem;}
.info-value{color:var(--text);font-weight:520;word-break:break-word;}
.mono{font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.95rem;}
.card-box{background:#F7F9FD;border:1px solid var(--border);border-radius:14px;padding:.8rem 1rem .6rem 1rem;margin-bottom:.3rem;}
.card-box .cb-label{font-size:.78rem;font-weight:700;letter-spacing:.05em;color:var(--muted);}

.banner{border-radius:14px;padding:.95rem 1.2rem;margin:.2rem 0 1rem 0;font-weight:600;display:flex;gap:10px;align-items:center;}
.banner.ok{background:var(--ok-soft);color:var(--ok);}
.banner.err{background:var(--err-soft);color:var(--err);}
.empty-state{text-align:center;padding:2.2rem 1rem;color:var(--muted);background:#fff;
  border:1px dashed #CBD5E6;border-radius:16px;}
.empty-state .es-icon{font-size:2.2rem;margin-bottom:.3rem;}

.stepper{display:flex;align-items:center;gap:10px;margin:0 0 1.3rem 0;flex-wrap:wrap;}
.step{display:flex;align-items:center;gap:9px;color:#9AA3B2;font-weight:600;font-size:.92rem;}
.step .dot{width:28px;height:28px;border-radius:50%;background:#E5E9F2;color:#6B7280;
  display:flex;align-items:center;justify-content:center;font-size:.85rem;font-weight:750;}
.step.active{color:var(--primary);}
.step.active .dot{background:var(--primary);color:#fff;box-shadow:0 0 0 4px rgba(29,78,216,.15);}
.step.done{color:var(--ok);}
.step.done .dot{background:var(--ok);color:#fff;}
.step-line{flex:0 0 36px;height:2px;background:#DDE3EE;}

.login-brand{text-align:center;margin:3.2rem 0 1.4rem 0;}
.login-brand .brand-logo{margin:0 auto 1rem auto;width:64px;height:64px;font-size:1.7rem;border-radius:18px;}
.login-brand .lb-title{font-size:1.65rem;font-weight:780;color:var(--text);}
.login-brand .lb-sub{color:var(--muted);margin-top:.25rem;}

@media (max-width: 640px){
  .block-container{padding-left:1rem;padding-right:1rem;}
  .info-label{width:90px;flex-basis:90px;}
  .ph-title{font-size:1.4rem;}
}
</style>
"""


def compact(markup: str) -> str:
    return "".join(line.strip() for line in markup.splitlines())


def esc(val) -> str:
    return html.escape(str(val)) if val not in (None, "") else ""


def page_header(icon: str, title: str, subtitle: str):
    st.markdown(compact(f"""
        <div class="page-header">
            <div class="ph-icon">{icon}</div>
            <div><div class="ph-title">{esc(title)}</div><div class="ph-sub">{esc(subtitle)}</div></div>
        </div>"""), unsafe_allow_html=True)


def stretch(fn, *args, **kwargs):
    try:
        return fn(*args, width="stretch", **kwargs)
    except Exception:
        return fn(*args, use_container_width=True, **kwargs)


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", name or "") if p]
    if not parts:
        return "J"
    return (parts[0][0] + (parts[1][0] if len(parts) > 1 else "")).upper()


def info_row(label: str, value_html: str) -> str:
    return f'<div class="info-row"><div class="info-label">{label}</div><div class="info-value">{value_html}</div></div>'


def render_member_card(row, norm_n: str, norm_e: str, idx: int, privacy_mode: bool):
    n_match = name_matches(row["full_name"], norm_n)
    e_match = email_matches(row["email"], norm_e)

    if norm_n and norm_e:
        if n_match and e_match:
            match_pill = '<span class="pill green">Cocok: Nama &amp; Email</span>'
        elif n_match:
            match_pill = '<span class="pill amber">Cocok Nama saja (email berbeda)</span>'
        else:
            match_pill = '<span class="pill amber">Cocok Email saja (nama berbeda)</span>'
    elif norm_n:
        match_pill = '<span class="pill blue">Cocok berdasarkan Nama</span>'
    else:
        match_pill = '<span class="pill green">Cocok berdasarkan Email</span>'

    em = row["email"] or ""
    if privacy_mode and em:
        em = mask_email(em)

    email_html = f'<span class="mono">{esc(em)}</span>' if em else "-"

    with st.container(border=True):
        st.markdown(compact(f"""
            <div class="member-head">
                <div class="avatar">{esc(initials(row['full_name']))}</div>
                <div>
                    <div class="member-name">{esc(row['full_name'])}</div>
                    <div class="pill-row">{match_pill}</div>
                </div>
            </div>"""), unsafe_allow_html=True)

        c_info, c_card = st.columns([3, 2], gap="large")
        with c_info:
            st.markdown(
                info_row("✉️ Email", email_html),
                unsafe_allow_html=True,
            )
        with c_card:
            st.markdown('<div class="card-box"><div class="cb-label">NOMOR KARTU JLC</div></div>',
                        unsafe_allow_html=True)
            st.code(row["card_no"], language=None)
            st.caption("Klik ikon di kanan kotak untuk menyalin nomor kartu.")

        with st.expander("✏️ Perbarui Nama / Email member ini"):
            with st.form(f"update_form_{row['card_no']}_{idx}"):
                u1, u2 = st.columns(2)
                new_name = u1.text_input("Nama", value=row["full_name"] or "")
                new_e = u2.text_input("Email Baru", value=row["email"] or "")
                if st.form_submit_button("Simpan Perubahan"):
                    nn_ = clean_text(new_name).upper() or row["full_name"]
                    ne_ = normalize_email(new_e)
                    conn = get_connection()
                    conn.execute(
                        "UPDATE members SET full_name = ?, email = ?, updated_at = ? WHERE card_no = ?",
                        (nn_, ne_, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["card_no"]),
                    )
                    conn.commit()
                    conn.close()
                    st.session_state.flash = f"Data **{nn_}** berhasil diperbarui."
                    st.rerun()


def render_stepper(step: int):
    labels = ["Unggah CSV", "Periksa Hasil", "Simpan ke Database"]
    parts = []
    for i, label in enumerate(labels, start=1):
        cls = "done" if i < step else ("active" if i == step else "")
        dot = "✓" if i < step else str(i)
        parts.append(f'<div class="step {cls}"><div class="dot">{dot}</div>{label}</div>')
        if i < len(labels):
            parts.append('<div class="step-line"></div>')
    return compact('<div class="stepper">' + "".join(parts) + "</div>")


# ==========================================
# INISIALISASI DATABASE & SESSION STATE
# ==========================================
init_db()
st.markdown(APP_CSS, unsafe_allow_html=True)

for key, default in {"role": None, "flash": None, "form_nonce": 0}.items():
    if key not in st.session_state:
        st.session_state[key] = default

# ==========================================
# GERBANG LOGIN (ADMIN LOKET vs KOORDINATOR)
# ==========================================
if st.session_state.role is None:
    st.markdown(compact("""
        <style>[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"]{display:none;}</style>
        <div class="login-brand">
            <div class="brand-logo">J</div>
            <div class="lb-title">JLC Member Portal</div>
            <div class="lb-sub">Masukkan PIN Admin Loket atau PIN Koordinator</div>
        </div>"""), unsafe_allow_html=True)

    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        with st.form("login_form"):
            pin_input = st.text_input("PIN Akses", type="password", placeholder="Masukkan PIN")
            if st.form_submit_button("Masuk", type="primary"):
                if pin_input == KOORDINATOR_PIN:
                    st.session_state.role = "koordinator"
                    st.rerun()
                elif pin_input == ADMIN_PIN:
                    st.session_state.role = "admin"
                    st.rerun()
                else:
                    st.error("PIN salah. Silakan coba lagi.")
    st.stop()

is_koordinator = st.session_state.role == "koordinator"

# ==========================================
# SIDEBAR & HAK AKSES BERDASARKAN ROLE
# ==========================================
MENU_VERIFY = "🔍 Verifikasi Member"
MENU_UPLOAD = "📤 Upload & Auto-Clean CSV"
MENU_DB = "📋 Database Member"

available_menus = [MENU_VERIFY, MENU_UPLOAD, MENU_DB] if is_koordinator else [MENU_VERIFY]
role_badge = (
    '<span class="role-badge koor">🔑 Akses: Koordinator</span>'
    if is_koordinator
    else '<span class="role-badge admin">👤 Akses: Admin Loket</span>'
)

with st.sidebar:
    st.markdown(compact(f"""
        <div class="brand">
            <div class="brand-logo">J</div>
            <div><div class="brand-name">Admin Portal JLC</div>
            <div class="brand-sub">Verifikasi member JNE Loyalty Card</div></div>
        </div>
        {role_badge}
        <div class="side-label">MENU</div>"""), unsafe_allow_html=True)

    menu = st.radio("Menu Operasional", available_menus,
                    index=0, label_visibility="collapsed")

    conn = get_connection()
    total_members = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    conn.close()

    st.markdown(compact(f"""
        <div class="side-label">RINGKASAN</div>
        <div class="stat-card"><div class="sc-label">Total Member Terdaftar</div>
        <div class="sc-value">{total_members:,}</div></div>"""), unsafe_allow_html=True)

    privacy_mode = st.toggle(
        "Mode Privasi Layar",
        value=False,
        help="Samarkan sebagian email saat layar terlihat pelanggan",
    )
    if privacy_mode:
        st.markdown('<div class="privacy-on">🛡️ Email sedang disamarkan</div>', unsafe_allow_html=True)

    st.divider()
    if st.button("🔒 Keluar / Kunci Layar"):
        st.session_state.role = None
        st.rerun()

# ==========================================
# HALAMAN 1: VERIFIKASI MEMBER (LIVE SEARCH TANPA ENTER)
# ==========================================
if menu == MENU_VERIFY:
    page_header("🔍", "Verifikasi Status Member JLC",
                "Ketik nama dan/atau alamat email pelanggan — hasil langsung muncul tanpa tekan Enter.")
    enable_instant_typing()

    nonce = st.session_state.form_nonce
    with st.container(border=True):
        col1, col2 = st.columns(2, gap="large")
        input_name = col1.text_input(
            "Nama Pelanggan",
            placeholder="Ketik huruf/nama (misal: f atau fauzan)...",
            key=f"in_name_{nonce}"
        )
        input_email = col2.text_input(
            "Alamat Email",
            placeholder="Ketik email atau nama depan email...",
            key=f"in_email_{nonce}"
        )
        if st.button("🧹 Bersihkan Pencarian"):
            st.session_state.flash = None
            st.session_state.form_nonce += 1
            st.rerun()

    norm_n = normalize_name_query(input_name)
    norm_e = normalize_email(input_email)

    if norm_n or norm_e:
        if st.session_state.flash:
            st.success(st.session_state.flash)
            st.session_state.flash = None

        conn = get_connection()
        conditions, params = [], []
        order_sql, order_params = "", []

        if norm_n:
            escaped_n = escape_like(norm_n)
            conditions.append("(UPPER(full_name) LIKE ? ESCAPE '\\')")
            params.append(f"%{escaped_n}%")

        if norm_e:
            clause, clause_params = email_search_clause(norm_e)
            conditions.append(clause)
            params.extend(clause_params)

        if norm_n and norm_e:
            escaped_n = escape_like(norm_n)
            e_clause, e_params = email_search_clause(norm_e)
            order_sql = f" ORDER BY (UPPER(full_name) LIKE ? ESCAPE '\\' AND {e_clause}) DESC, (UPPER(full_name) LIKE ? ESCAPE '\\') DESC"
            order_params = [f"%{escaped_n}%"] + e_params + [f"{escaped_n}%"]
        elif norm_n:
            escaped_n = escape_like(norm_n)
            order_sql = " ORDER BY (UPPER(full_name) LIKE ? ESCAPE '\\') DESC, UPPER(full_name) ASC"
            order_params = [f"{escaped_n}%"]

        rows = conn.execute(
            f"SELECT * FROM members WHERE {' OR '.join(conditions)}{order_sql} LIMIT ?",
            params + order_params + [MAX_RESULTS + 1],
        ).fetchall()
        conn.close()

        if norm_n and norm_e and any(name_matches(r["full_name"], norm_n) and email_matches(r["email"], norm_e) for r in rows):
            rows = [r for r in rows if name_matches(r["full_name"], norm_n) and email_matches(r["email"], norm_e)]

        truncated = len(rows) > MAX_RESULTS
        results = rows[:MAX_RESULTS]

        st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)

        if results:
            if truncated:
                banner = f"✅ Ditemukan lebih dari {MAX_RESULTS} akun. Menampilkan {MAX_RESULTS} teratas, lanjutkan mengetik agar lebih spesifik"
            else:
                banner = f"✅ Ditemukan {len(results)} akun JLC yang cocok"
            st.markdown(f'<div class="banner ok">{banner}</div>', unsafe_allow_html=True)
            for idx, row in enumerate(results, start=1):
                render_member_card(row, norm_n, norm_e, idx, privacy_mode)
        else:
            st.markdown('<div class="banner err">❌ Pelanggan belum terdaftar sebagai member JLC</div>',
                        unsafe_allow_html=True)
            st.caption("Daftarkan pelanggan secara cepat di bawah ini agar transaksi hari ini tetap tercatat.")

            with st.form("quick_register_form"):
                st.markdown("#### ➕ Registrasi Cepat Member Baru")
                r1, r2, r3 = st.columns(3, gap="large")
                reg_card = r1.text_input("Nomor Kartu JLC Baru *",
                                         value=f"#NEW-{datetime.now().strftime('%y%m%d%H%M')}")
                reg_name = r2.text_input("Nama Lengkap Pelanggan *", value=norm_n)
                reg_email = r3.text_input("Alamat Email *", value=norm_e if "@" in norm_e else "")

                if st.form_submit_button("Simpan & Daftarkan Member", type="primary"):
                    if not reg_name.strip() or not reg_card.strip() or not normalize_email(reg_email):
                        st.warning("Nomor Kartu, Nama Lengkap, dan Alamat Email wajib diisi.")
                    else:
                        card_final = normalize_card_no(reg_card)
                        name_final = clean_text(reg_name).upper()
                        email_final = normalize_email(reg_email)
                        new_df = pd.DataFrame([{
                            "card_no": card_final,
                            "full_name": name_final,
                            "email": email_final,
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }])
                        upsert_members(new_df)
                        st.session_state.flash = f"Member **{name_final}** berhasil didaftarkan dengan nomor `{card_final}`."
                        st.rerun()
    else:
        st.markdown(compact("""
            <div class="empty-state"><div class="es-icon">🪪</div>
            <div><b>Mulai ketik untuk mencari</b></div>
            <div>Ketik huruf atau nama pelanggan di atas — hasil langsung muncul otomatis.</div></div>"""),
            unsafe_allow_html=True)

# ==========================================
# HALAMAN 2: UPLOAD & AUTO-CLEAN CSV (KOORDINATOR ONLY)
# ==========================================
elif menu == MENU_UPLOAD:
    if not is_koordinator:
        st.error("⛔ Akses ditolak. Halaman ini hanya dapat diakses oleh Koordinator.")
        st.stop()

    page_header("📤", "Import Data Member via CSV",
                "Unggah file export JLC. Sistem otomatis mengambil No. Kartu, Nama, dan Email.")

    stepper_ph = st.empty()
    step = 1
    stepper_ph.markdown(render_stepper(step), unsafe_allow_html=True)

    with st.expander("ℹ️ Apa saja yang dibersihkan otomatis?"):
        st.markdown(
            "- Encoding file (UTF-8 / CP1252 / Latin-1) dan karakter rusak seperti `¿`\n"
            "- Format nomor kartu diseragamkan dengan awalan `#`\n"
            "- Email dibersihkan dari tab/spasi tersembunyi dan diubah ke huruf kecil\n"
            "- Duplikat nomor kartu digabung (data terakhir yang dipakai)"
        )

    uploaded_file = st.file_uploader("Pilih file CSV Member JLC", type=["csv"],
                                     help="Contoh nama file: Member JLC.csv")

    if uploaded_file is not None:
        try:
            with st.spinner("Memproses dan membersihkan data CSV…"):
                clean_df, enc, stats = process_uploaded_csv(uploaded_file)
            step = 2

            st.success(f"File berhasil dibaca (encoding: `{enc}`) dan dibersihkan.")

            m1, m2, m3 = st.columns(3)
            m1.metric("Siap Diimpor", f"{len(clean_df):,}", help="Jumlah baris unik setelah pembersihan")
            m2.metric("Email Valid", f"{stats['valid_email']:,}", help="Jumlah member dengan format email valid")
            m3.metric("Email Perlu Dicek", f"{stats['invalid_email']:,}", help="Baris dengan format email tidak lengkap")

            st.markdown("#### Pratinjau hasil (10 baris pertama)")
            stretch(
                st.dataframe,
                clean_df[["card_no", "full_name", "email"]].head(10),
                hide_index=True,
                column_config={
                    "card_no": "No. Kartu",
                    "full_name": "Nama",
                    "email": "Email",
                },
            )

            st.markdown("<div style='height:.4rem'></div>", unsafe_allow_html=True)
            if st.button("🚀 Simpan / Update ke Database Sekarang", type="primary"):
                with st.spinner("Menyimpan ke database…"):
                    saved_count = upsert_members(clean_df)
                step = 4
                st.success(f"Berhasil menyimpan/memperbarui **{saved_count:,}** data member ke database.")
            stepper_ph.markdown(render_stepper(3 if step == 2 else 4), unsafe_allow_html=True)
        except Exception as e:
            st.error(f"Terjadi kesalahan saat memproses file: {e}")

# ==========================================
# HALAMAN 3: DATABASE MEMBER (KOORDINATOR ONLY)
# ==========================================
elif menu == MENU_DB:
    if not is_koordinator:
        st.error("⛔ Akses ditolak. Halaman ini hanya dapat diakses oleh Koordinator.")
        st.stop()

    page_header("📋", "Daftar Seluruh Member JLC", "Ketik huruf/kata kunci — hasil langsung terfilter otomatis tanpa Enter.")
    enable_instant_typing()

    conn = get_connection()
    df_all = pd.read_sql_query(
        "SELECT card_no, full_name, email, updated_at FROM members ORDER BY updated_at DESC",
        conn
    )
    conn.close()

    if df_all.empty:
        st.markdown(compact("""
            <div class="empty-state"><div class="es-icon">🗂️</div>
            <div><b>Database masih kosong</b></div>
            <div>Unggah file CSV pada menu <b>Upload &amp; Auto-Clean CSV</b> untuk mulai.</div></div>"""),
            unsafe_allow_html=True)
    else:
        with_email = int((df_all["email"].fillna("") != "").sum())
        last_upd = str(df_all["updated_at"].iloc[0] or "-")[:16]

        k1, k2, k3 = st.columns(3)
        k1.metric("Total Member", f"{len(df_all):,}")
        k2.metric("Punya Email", f"{with_email:,}")
        k3.metric("Pembaruan Terakhir", last_upd)

        st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)
        filter_text = st.text_input(
            "Cari member",
            placeholder="Ketik huruf/kata kunci (misal: f) — otomatis memfilter tanpa Enter...",
        )

        df_show = matches_db_query(df_all, filter_text) if filter_text else df_all

        st.caption(f"Menampilkan **{len(df_show):,}** dari **{len(df_all):,}** member")

        df_view = df_show[["card_no", "full_name", "email"]].copy()
        if privacy_mode:
            df_view["email"] = df_view["email"].fillna("").map(lambda x: mask_email(x) if x else "")

        stretch(
            st.dataframe,
            df_view,
            height=460,
            hide_index=True,
            column_config={
                "card_no": "No. Kartu",
                "full_name": "Nama",
                "email": "Email",
            },
        )

        df_export = df_show[["card_no", "full_name", "email"]].rename(columns={
            "card_no": "No. Kartu",
            "full_name": "Nama",
            "email": "Email",
        })
        csv_export = df_export.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="📥 Download Data Bersih (CSV)",
            data=csv_export,
            file_name=f"Member_JLC_Clean_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
        )
        
