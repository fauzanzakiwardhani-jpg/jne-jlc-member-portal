import html
import re
import sqlite3
from datetime import datetime
import pandas as pd
import streamlit as st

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
ADMIN_PIN = "1234"  # Ubah PIN login admin sesuai kebutuhan cabang


def get_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS members (
            card_no TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            phone_primary TEXT,
            phone_secondary TEXT,
            email TEXT,
            city TEXT,
            address TEXT,
            zone_name TEXT,
            status TEXT DEFAULT 'VALID',
            reg_date TEXT,
            updated_at TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_phone_primary ON members(phone_primary)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_phone_secondary ON members(phone_secondary)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_email ON members(email)")
    conn.commit()
    conn.close()


# ==========================================
# FUNGSI NORMALISASI & AUTO-CLEANING
# ==========================================
def normalize_phone(val) -> str:
    """Mengubah berbagai format nomor Indonesia (+628, 628, +6208, 8, +68) menjadi baku 08..."""
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if digits.startswith("6208"):
        digits = "08" + digits[4:]
    elif digits.startswith("62"):
        digits = "0" + digits[2:]
    elif digits.startswith("8"):
        digits = "0" + digits
    elif digits.startswith("68") and len(digits) >= 10:
        digits = "0" + digits[1:]
    return digits


def is_valid_phone(digits: str) -> bool:
    """Validasi nomor HP (08..., 10-14 digit) atau telepon rumah (021..., dll.)"""
    if not digits:
        return False
    return bool(re.match(r"^(08\d{8,12}|0[2-79]\d{6,10})$", digits))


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


def normalize_card_no(val) -> str:
    """Memastikan format Card No seragam diawali #"""
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if not s:
        return ""
    return s if s.startswith("#") else f"#{s}"


def mask_phone(phone: str) -> str:
    """Menyamarkan sebagian digit nomor HP untuk privasi layar loket"""
    if not phone or len(phone) < 7:
        return phone or "-"
    return f"{phone[:4]}****{phone[-3:]}"


def mask_email(email: str) -> str:
    """Menyamarkan sebagian email untuk privasi layar loket"""
    if not email or "@" not in email:
        return email or "-"
    user, domain = email.split("@", 1)
    if len(user) <= 2:
        return f"{user[0]}***@{domain}"
    return f"{user[:2]}***{user[-1]}@{domain}"


MIN_PHONE_DIGITS = 6   # minimal digit agar pencarian sebagian tidak terlalu luas
MAX_RESULTS = 20       # batas kartu hasil yang ditampilkan


def phone_flags(row, query: str):
    """Kembalikan (cocok_persis, cocok_awalan) untuk nomor HP pada satu baris member."""
    if not query:
        return False, False
    phones = [row["phone_primary"] or "", row["phone_secondary"] or ""]
    exact = query in phones
    partial = (not exact) and any(ph.startswith(query) for ph in phones)
    return exact, partial


def email_search_clause(query: str):
    """Kembalikan (kondisi SQL, parameter) untuk pencarian email.
    - Jika ada '@' -> cocok persis dengan email lengkap.
    - Jika tanpa '@' -> cocok persis dengan bagian sebelum '@' (domain apa pun)."""
    if "@" in query:
        return "(email = ?)", [query]
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "(email LIKE ? ESCAPE '\\')", [f"{escaped}@%"]


def email_matches(row_email: str, query: str) -> bool:
    """Apakah email di database cocok dengan input pencarian (lengkap atau hanya nama depan)."""
    if not query or not row_email:
        return False
    if "@" in query:
        return row_email == query
    return row_email.split("@", 1)[0] == query


def process_uploaded_csv(uploaded_file):
    """Membaca dan membersihkan file CSV mentah JLC (mendukung cp1252 / latin1 / utf-8)"""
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
        "phone_fixed": 0,
        "recovered_from_mobile": 0,
        "invalid_both": 0,
    }

    for _, row in df.iterrows():
        card_no = normalize_card_no(row.get("Card No"))
        if not card_no:
            continue

        full_name = clean_text(row.get("Name")) or "MEMBER JLC"
        raw_phone = row.get("Phone")
        raw_mobile = row.get("Mobile Phone")

        p1 = normalize_phone(raw_phone)
        p2 = normalize_phone(raw_mobile)

        if str(raw_phone).strip() != p1 and p1 != "":
            stats["phone_fixed"] += 1

        # Jika Phone utama rusak/berisi teks, tetapi Mobile Phone valid -> pulihkan dari Mobile Phone
        if not is_valid_phone(p1) and is_valid_phone(p2):
            p1, p2 = p2, ""
            stats["recovered_from_mobile"] += 1
        elif p1 == p2:
            p2 = ""

        email = normalize_email(row.get("Email Address"))
        has_valid_contact = is_valid_phone(p1) or is_valid_phone(p2) or ("@" in email and "." in email)
        if not has_valid_contact:
            stats["invalid_both"] += 1

        cleaned_rows.append({
            "card_no": card_no,
            "full_name": full_name,
            "phone_primary": p1,
            "phone_secondary": p2,
            "email": email,
            "city": clean_text(row.get("City")),
            "address": clean_text(row.get("Address")),
            "zone_name": clean_text(row.get("Zone Name")),
            "status": clean_text(row.get("Status")) or "VALID",
            "reg_date": clean_text(row.get("Reg Date")),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        })

    clean_df = pd.DataFrame(cleaned_rows).drop_duplicates(subset=["card_no"], keep="last")
    return clean_df, used_encoding, stats


def upsert_members(clean_df: pd.DataFrame) -> int:
    """Menyimpan hasil bersih ke SQLite (Insert baru atau Update jika Card No sudah ada)"""
    conn = get_connection()
    cur = conn.cursor()
    records = clean_df.to_records(index=False)
    sql = """
        INSERT INTO members (
            card_no, full_name, phone_primary, phone_secondary,
            email, city, address, zone_name, status, reg_date, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(card_no) DO UPDATE SET
            full_name = excluded.full_name,
            phone_primary = excluded.phone_primary,
            phone_secondary = excluded.phone_secondary,
            email = excluded.email,
            city = excluded.city,
            address = excluded.address,
            zone_name = excluded.zone_name,
            status = excluded.status,
            reg_date = excluded.reg_date,
            updated_at = excluded.updated_at
    """
    cur.executemany(sql, list(records))
    conn.commit()
    count = len(clean_df)
    conn.close()
    return count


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

/* ---------- Kerangka umum ---------- */
.stApp{background:linear-gradient(180deg,#F4F6FB 0%,#EEF2FA 100%);}
#MainMenu, footer, [data-testid="stDeployButton"]{visibility:hidden;}
header[data-testid="stHeader"]{background:transparent;}
.block-container{padding-top:2.2rem;padding-bottom:3.5rem;max-width:1080px;}
h1,h2,h3{letter-spacing:-0.01em;color:var(--text);}
p, li, label{line-height:1.55;}

/* ---------- Header halaman ---------- */
.page-header{display:flex;align-items:center;gap:16px;margin:0 0 1.4rem 0;}
.ph-icon{width:54px;height:54px;border-radius:16px;background:var(--primary-soft);
  display:flex;align-items:center;justify-content:center;font-size:1.65rem;flex:0 0 54px;}
.ph-title{font-size:1.7rem;font-weight:750;color:var(--text);line-height:1.2;margin:0;}
.ph-sub{color:var(--muted);font-size:.98rem;margin:.2rem 0 0 0;}

/* ---------- Sidebar ---------- */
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

/* ---------- Input & tombol ---------- */
[data-testid="stTextInput"] label p, [data-testid="stFileUploader"] label p,
[data-testid="stSelectbox"] label p{font-weight:600;font-size:.92rem;color:var(--text);}
[data-testid="stTextInput"] [data-baseweb="input"], [data-testid="stSelectbox"] [data-baseweb="select"] > div{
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

/* ---------- Form, kartu, metrik ---------- */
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

/* ---------- Kartu member ---------- */
.member-head{display:flex;align-items:center;gap:14px;margin:.3rem 0 .6rem 0;}
.avatar{width:52px;height:52px;flex:0 0 52px;border-radius:50%;background:var(--primary-soft);
  color:var(--primary);font-weight:800;font-size:1.1rem;display:flex;align-items:center;justify-content:center;}
.member-name{font-size:1.3rem;font-weight:750;color:var(--text);line-height:1.25;}
.pill-row{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;}
.pill{display:inline-block;padding:3px 11px;border-radius:999px;font-size:.78rem;font-weight:650;}
.pill.green{background:var(--ok-soft);color:var(--ok);}
.pill.amber{background:var(--warn-soft);color:var(--warn);}
.pill.red{background:var(--err-soft);color:var(--err);}
.pill.blue{background:var(--primary-soft);color:var(--primary);}
.pill.gray{background:#EEF1F6;color:#4B5563;}
.info-row{display:flex;gap:14px;padding:.62rem 0;border-bottom:1px solid #EFF2F8;}
.info-row:last-child{border-bottom:none;}
.info-label{width:112px;flex:0 0 112px;color:var(--muted);font-size:.86rem;}
.info-value{color:var(--text);font-weight:520;word-break:break-word;}
.mono{font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.95rem;}
.card-box{background:#F7F9FD;border:1px solid var(--border);border-radius:14px;padding:.9rem 1rem .4rem 1rem;}
.card-box .cb-label{font-size:.78rem;font-weight:700;letter-spacing:.05em;color:var(--muted);margin-bottom:.3rem;}
.card-box .cb-zone{font-size:.84rem;color:var(--muted);margin:.1rem 0 .5rem 0;}

/* ---------- Banner & empty state ---------- */
.banner{border-radius:14px;padding:.95rem 1.2rem;margin:.2rem 0 1rem 0;font-weight:600;display:flex;gap:10px;align-items:center;}
.banner.ok{background:var(--ok-soft);color:var(--ok);}
.banner.err{background:var(--err-soft);color:var(--err);}
.empty-state{text-align:center;padding:2.2rem 1rem;color:var(--muted);background:#fff;
  border:1px dashed #CBD5E6;border-radius:16px;}
.empty-state .es-icon{font-size:2.2rem;margin-bottom:.3rem;}

/* ---------- Stepper upload ---------- */
.stepper{display:flex;align-items:center;gap:10px;margin:0 0 1.3rem 0;flex-wrap:wrap;}
.step{display:flex;align-items:center;gap:9px;color:#9AA3B2;font-weight:600;font-size:.92rem;}
.step .dot{width:28px;height:28px;border-radius:50%;background:#E5E9F2;color:#6B7280;
  display:flex;align-items:center;justify-content:center;font-size:.85rem;font-weight:750;}
.step.active{color:var(--primary);}
.step.active .dot{background:var(--primary);color:#fff;box-shadow:0 0 0 4px rgba(29,78,216,.15);}
.step.done{color:var(--ok);}
.step.done .dot{background:var(--ok);color:#fff;}
.step-line{flex:0 0 36px;height:2px;background:#DDE3EE;}

/* ---------- Login ---------- */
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
    """Hilangkan indentasi agar HTML tidak dianggap code-block oleh Markdown."""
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
    """Lebar penuh yang kompatibel lintas versi Streamlit (width='stretch' vs use_container_width)."""
    try:
        return fn(*args, width="stretch", **kwargs)
    except Exception:
        return fn(*args, use_container_width=True, **kwargs)


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", name or "") if p]
    if not parts:
        return "J"
    return (parts[0][0] + (parts[1][0] if len(parts) > 1 else "")).upper()


def status_pill(status: str) -> str:
    s = (status or "").strip().upper()
    if s == "VALID":
        cls = "green"
    elif s in {"INVALID", "BLOCKED", "EXPIRED", "NONAKTIF", "NON AKTIF"}:
        cls = "red"
    else:
        cls = "amber"
    return f'<span class="pill {cls}">Status: {esc(s or "-")}</span>'


def info_row(label: str, value_html: str) -> str:
    return f'<div class="info-row"><div class="info-label">{label}</div><div class="info-value">{value_html}</div></div>'


def render_member_card(row, norm_p: str, norm_e: str, idx: int, privacy_mode: bool):
    ph_exact, ph_partial = phone_flags(row, norm_p)
    phone_match = ph_exact or ph_partial
    email_match = email_matches(row["email"], norm_e)

    if norm_p and norm_e:
        if phone_match and email_match:
            match_pill = '<span class="pill green">Cocok: No. HP &amp; Email</span>'
        elif phone_match:
            match_pill = '<span class="pill amber">Cocok No. HP saja (email berbeda)</span>'
        else:
            match_pill = '<span class="pill amber">Cocok Email saja (No. HP berbeda)</span>'
    elif ph_partial:
        match_pill = '<span class="pill blue">Cocok sebagian (awalan No. HP)</span>'
    else:
        match_pill = '<span class="pill green">Terverifikasi</span>'

    p1 = row["phone_primary"] or ""
    p2 = row["phone_secondary"] or ""
    em = row["email"] or ""
    if privacy_mode:
        p1, p2, em = mask_phone(p1) if p1 else "", mask_phone(p2) if p2 else "", mask_email(em) if em else ""

    phone_html = f'<span class="mono">{esc(p1) or "-"}</span>'
    if p2:
        phone_html += f' &nbsp;/&nbsp; <span class="mono">{esc(p2)}</span>'
    email_html = f'<span class="mono">{esc(em)}</span>' if em else "-"

    address = row["address"] or ""
    addr_short = (address[:70] + "…") if len(address) > 70 else address
    location = " — ".join(x for x in [row["city"] or "", addr_short] if x) or "-"

    with st.container(border=True):
        st.markdown(compact(f"""
            <div class="member-head">
                <div class="avatar">{esc(initials(row['full_name']))}</div>
                <div>
                    <div class="member-name">{esc(row['full_name'])}</div>
                    <div class="pill-row">{match_pill}{status_pill(row['status'])}
                        <span class="pill gray">Reg: {esc(row['reg_date']) or '-'}</span></div>
                </div>
            </div>"""), unsafe_allow_html=True)

        c_info, c_card = st.columns([3, 2], gap="large")
        with c_info:
            st.markdown(
                info_row("📞 No. HP", phone_html)
                + info_row("✉️ Email", email_html)
                + info_row("📍 Lokasi", esc(location)),
                unsafe_allow_html=True,
            )
        with c_card:
            st.markdown('<div class="card-box"><div class="cb-label">NOMOR KARTU JLC</div>'
                        f'<div class="cb-zone">Cabang/Zona: {esc(row["zone_name"]) or "-"}</div></div>',
                        unsafe_allow_html=True)
            st.code(row["card_no"], language=None)
            st.caption("Klik ikon di kanan kotak untuk menyalin nomor kartu.")

        with st.expander("✏️ Perbarui No. HP / Email member ini"):
            with st.form(f"update_form_{row['card_no']}_{idx}"):
                u1, u2 = st.columns(2)
                new_p = u1.text_input("No. HP Baru", value=row["phone_primary"] or "")
                new_e = u2.text_input("Email Baru", value=row["email"] or "")
                if st.form_submit_button("Simpan Perubahan Kontak"):
                    np_, ne_ = normalize_phone(new_p), normalize_email(new_e)
                    conn = get_connection()
                    conn.execute(
                        "UPDATE members SET phone_primary = ?, email = ?, updated_at = ? WHERE card_no = ?",
                        (np_, ne_, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["card_no"]),
                    )
                    conn.commit()
                    conn.close()
                    st.session_state.search = (np_, ne_)
                    st.session_state.flash = f"Kontak **{row['full_name']}** berhasil diperbarui."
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

for key, default in {"authenticated": False, "search": None, "flash": None, "form_nonce": 0}.items():
    if key not in st.session_state:
        st.session_state[key] = default

# ==========================================
# GERBANG LOGIN SEDERHANA (KEAMANAN DATA)
# ==========================================
if not st.session_state.authenticated:
    st.markdown(compact("""
        <style>[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"]{display:none;}</style>
        <div class="login-brand">
            <div class="brand-logo">J</div>
            <div class="lb-title">JLC Member Portal</div>
            <div class="lb-sub">Masukkan PIN Admin Loket untuk mengakses data member</div>
        </div>"""), unsafe_allow_html=True)

    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        with st.form("login_form"):
            pin_input = st.text_input("PIN Admin", type="password", placeholder="Masukkan PIN")
            if st.form_submit_button("Masuk", type="primary"):
                if pin_input == ADMIN_PIN:
                    st.session_state.authenticated = True
                    st.rerun()
                else:
                    st.error("PIN Admin salah. Silakan coba lagi.")
    st.stop()

# ==========================================
# SIDEBAR & STATISTIK RINGKAS
# ==========================================
MENU_VERIFY = "🔍 Verifikasi Member"
MENU_UPLOAD = "📤 Upload & Auto-Clean CSV"
MENU_DB = "📋 Database Member"

with st.sidebar:
    st.markdown(compact("""
        <div class="brand">
            <div class="brand-logo">J</div>
            <div><div class="brand-name">Admin Portal JLC</div>
            <div class="brand-sub">Verifikasi &amp; manajemen member JNE Loyalty Card</div></div>
        </div>
        <div class="side-label">MENU</div>"""), unsafe_allow_html=True)

    menu = st.radio("Menu Operasional", [MENU_VERIFY, MENU_UPLOAD, MENU_DB],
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
        help="Samarkan sebagian nomor HP & email saat layar terlihat pelanggan",
    )
    if privacy_mode:
        st.markdown('<div class="privacy-on">🛡️ Data kontak sedang disamarkan</div>', unsafe_allow_html=True)

    st.divider()
    if st.button("🔒 Keluar / Kunci Layar"):
        st.session_state.authenticated = False
        st.session_state.search = None
        st.rerun()

# ==========================================
# HALAMAN 1: VERIFIKASI MEMBER (LOKET)
# ==========================================
if menu == MENU_VERIFY:
    page_header("🔍", "Verifikasi Status Member JLC",
                "Masukkan nomor telepon dan/atau email pelanggan untuk mengecek keanggotaan.")

    nonce = st.session_state.form_nonce
    with st.form("search_form", clear_on_submit=False):
        col1, col2 = st.columns(2, gap="large")
        input_phone = col1.text_input("Nomor Telepon / WhatsApp",
                                      placeholder="Contoh: 085715020650 atau cukup 0857150",
                                      key=f"in_phone_{nonce}")
        input_email = col2.text_input("Alamat Email",
                                      placeholder="Contoh: pelanggan@gmail.com atau cukup: pelanggan",
                                      key=f"in_email_{nonce}")
        b1, b2 = st.columns([3, 1])
        submitted = b1.form_submit_button("🔍 Cek Status Member", type="primary")
        cleared = b2.form_submit_button("Bersihkan")

    if cleared:
        st.session_state.search = None
        st.session_state.flash = None
        st.session_state.form_nonce += 1
        st.rerun()

    if submitted:
        p, e = normalize_phone(input_phone), normalize_email(input_email)
        if not p and not e:
            st.session_state.search = None
            st.warning("Harap isi minimal **Nomor Telepon** atau **Alamat Email** terlebih dahulu.")
        elif p and len(p) < MIN_PHONE_DIGITS:
            st.session_state.search = None
            st.warning(f"Nomor telepon minimal **{MIN_PHONE_DIGITS} digit** agar hasil pencarian tidak terlalu banyak.")
        else:
            st.session_state.search = (p, e)

    search = st.session_state.search
    if search:
        norm_p, norm_e = search

        if st.session_state.flash:
            st.success(st.session_state.flash)
            st.session_state.flash = None

        conn = get_connection()
        conditions, params = [], []
        order_sql, order_params = "", []
        if norm_p:
            conditions.append("(phone_primary LIKE ? OR phone_secondary LIKE ?)")
            params.extend([f"{norm_p}%", f"{norm_p}%"])
            order_sql = " ORDER BY (phone_primary = ? OR phone_secondary = ?) DESC"
            order_params = [norm_p, norm_p]
        if norm_e:
            clause, clause_params = email_search_clause(norm_e)
            conditions.append(clause)
            params.extend(clause_params)
        rows = conn.execute(
            f"SELECT * FROM members WHERE {' OR '.join(conditions)}{order_sql} LIMIT ?",
            params + order_params + [MAX_RESULTS + 1],
        ).fetchall()
        conn.close()

        # Jika ada yang cocok persis dengan nomor lengkap, sembunyikan yang hanya cocok awalan nomor
        if norm_p and any(phone_flags(r, norm_p)[0] for r in rows):
            rows = [r for r in rows if phone_flags(r, norm_p)[0] or email_matches(r["email"], norm_e)]
        truncated = len(rows) > MAX_RESULTS
        results = rows[:MAX_RESULTS]

        st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)

        if results:
            if truncated:
                banner = f"✅ Ditemukan lebih dari {MAX_RESULTS} akun. Menampilkan {MAX_RESULTS} teratas, lengkapi nomor agar lebih spesifik"
            else:
                banner = f"✅ Ditemukan {len(results)} akun JLC yang cocok"
            st.markdown(f'<div class="banner ok">{banner}</div>', unsafe_allow_html=True)
            for idx, row in enumerate(results, start=1):
                render_member_card(row, norm_p, norm_e, idx, privacy_mode)
        else:
            st.markdown('<div class="banner err">❌ Pelanggan belum terdaftar sebagai member JLC</div>',
                        unsafe_allow_html=True)
            st.caption("Daftarkan pelanggan secara cepat di bawah ini agar transaksi hari ini tetap tercatat.")

            with st.form("quick_register_form"):
                st.markdown("#### ➕ Registrasi Cepat Member Baru")
                r1, r2 = st.columns(2, gap="large")
                reg_card = r1.text_input("Nomor Kartu JLC Baru *",
                                         value=f"#NEW-{datetime.now().strftime('%y%m%d%H%M')}")
                reg_name = r2.text_input("Nama Lengkap Pelanggan *")
                r3, r4 = st.columns(2, gap="large")
                reg_phone = r3.text_input("Nomor Telepon", value=norm_p if is_valid_phone(norm_p) else "")
                reg_email = r4.text_input("Alamat Email", value=norm_e if "@" in norm_e else "")
                r5, r6 = st.columns(2, gap="large")
                reg_city = r5.text_input("Kota", value="CKR")
                reg_addr = r6.text_input("Alamat Singkat")

                if st.form_submit_button("Simpan & Daftarkan Member", type="primary"):
                    if not reg_name.strip() or not reg_card.strip():
                        st.warning("Nomor Kartu dan Nama Lengkap wajib diisi.")
                    elif not normalize_phone(reg_phone) and not normalize_email(reg_email):
                        st.warning("Isi minimal Nomor Telepon atau Alamat Email.")
                    else:
                        card_final = normalize_card_no(reg_card)
                        new_df = pd.DataFrame([{
                            "card_no": card_final,
                            "full_name": clean_text(reg_name).upper(),
                            "phone_primary": normalize_phone(reg_phone),
                            "phone_secondary": "",
                            "email": normalize_email(reg_email),
                            "city": clean_text(reg_city).upper(),
                            "address": clean_text(reg_addr).upper(),
                            "zone_name": "CABANG UTAMA",
                            "status": "VALID",
                            "reg_date": datetime.now().strftime("%d-%b-%y").upper(),
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }])
                        upsert_members(new_df)
                        st.session_state.search = (normalize_phone(reg_phone), normalize_email(reg_email))
                        st.session_state.flash = f"Member **{reg_name}** berhasil didaftarkan dengan nomor `{card_final}`."
                        st.rerun()
    else:
        st.markdown(compact("""
            <div class="empty-state"><div class="es-icon">🪪</div>
            <div><b>Belum ada pencarian</b></div>
            <div>Isi nomor telepon atau email di atas, lalu tekan <b>Cek Status Member</b>.</div></div>"""),
            unsafe_allow_html=True)

# ==========================================
# HALAMAN 2: UPLOAD & AUTO-CLEAN CSV
# ==========================================
elif menu == MENU_UPLOAD:
    page_header("📤", "Import Data Member via CSV",
                "Unggah file export JLC. Sistem membersihkan data sebelum disimpan.")

    stepper_ph = st.empty()
    step = 1
    stepper_ph.markdown(render_stepper(step), unsafe_allow_html=True)

    with st.expander("ℹ️ Apa saja yang dibersihkan otomatis?"):
        st.markdown(
            "- Encoding file (UTF-8 / CP1252 / Latin-1) dan karakter rusak seperti `¿`\n"
            "- Format nomor HP distandarkan ke `08…` (dari `+62`, `62`, `8`, dll.)\n"
            "- Nomor dipulihkan dari kolom *Mobile Phone* bila kolom *Phone* rusak\n"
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

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Siap Diimpor", f"{len(clean_df):,}", help="Jumlah baris unik setelah pembersihan")
            m2.metric("No. HP Dirapikan", f"{stats['phone_fixed']:,}", help="Format nomor HP yang distandarkan")
            m3.metric("Dipulihkan", f"{stats['recovered_from_mobile']:,}", help="Nomor diambil dari kolom Mobile Phone")
            m4.metric("Perlu Dicek", f"{stats['invalid_both']:,}", help="Baris tanpa kontak valid")

            st.markdown("#### Pratinjau hasil (10 baris pertama)")
            stretch(
                st.dataframe,
                clean_df[["card_no", "full_name", "phone_primary", "phone_secondary", "email", "city", "status"]].head(10),
                hide_index=True,
                column_config={
                    "card_no": "No. Kartu", "full_name": "Nama", "phone_primary": "No. HP",
                    "phone_secondary": "No. HP 2", "email": "Email", "city": "Kota", "status": "Status",
                },
            )

            st.markdown("<div style='height:.4rem'></div>", unsafe_allow_html=True)
            if st.button("🚀 Simpan / Update ke Database Sekarang", type="primary"):
                with st.spinner("Menyimpan ke database…"):
                    saved_count = upsert_members(clean_df)
                step = 4  # semua langkah selesai
                st.success(f"Berhasil menyimpan/memperbarui **{saved_count:,}** data member ke database.")
            stepper_ph.markdown(render_stepper(3 if step == 2 else 4), unsafe_allow_html=True)
        except Exception as e:
            st.error(f"Terjadi kesalahan saat memproses file: {e}")

# ==========================================
# HALAMAN 3: DATABASE MEMBER
# ==========================================
elif menu == MENU_DB:
    page_header("📋", "Daftar Seluruh Member JLC", "Cari, tinjau, dan unduh data member yang sudah bersih.")

    conn = get_connection()
    df_all = pd.read_sql_query("SELECT * FROM members ORDER BY updated_at DESC", conn)
    conn.close()

    if df_all.empty:
        st.markdown(compact("""
            <div class="empty-state"><div class="es-icon">🗂️</div>
            <div><b>Database masih kosong</b></div>
            <div>Unggah file CSV pada menu <b>Upload &amp; Auto-Clean CSV</b> untuk mulai.</div></div>"""),
            unsafe_allow_html=True)
    else:
        with_phone = int((df_all["phone_primary"].fillna("") != "").sum())
        with_email = int((df_all["email"].fillna("") != "").sum())
        last_upd = str(df_all["updated_at"].iloc[0] or "-")[:16]

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Total Member", f"{len(df_all):,}")
        k2.metric("Punya No. HP", f"{with_phone:,}")
        k3.metric("Punya Email", f"{with_email:,}")
        k4.metric("Pembaruan Terakhir", last_upd)

        st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)
        f1, f2 = st.columns([3, 1], gap="large")
        filter_text = f1.text_input("Cari member", placeholder="Nama, No. Kartu, No. HP, atau Email")
        statuses = ["Semua"] + sorted([s for s in df_all["status"].dropna().unique() if s])
        status_pick = f2.selectbox("Status", statuses)

        df_show = df_all
        if filter_text:
            ft = filter_text.strip()
            mask = pd.Series(False, index=df_all.index)
            for col in ["full_name", "card_no", "phone_primary", "phone_secondary", "email"]:
                mask |= df_all[col].fillna("").str.contains(ft, case=False, regex=False)
            df_show = df_show[mask]
        if status_pick != "Semua":
            df_show = df_show[df_show["status"] == status_pick]

        st.caption(f"Menampilkan **{len(df_show):,}** dari **{len(df_all):,}** member")

        df_view = df_show.copy()
        if privacy_mode:
            df_view["phone_primary"] = df_view["phone_primary"].fillna("").map(lambda x: mask_phone(x) if x else "")
            df_view["phone_secondary"] = df_view["phone_secondary"].fillna("").map(lambda x: mask_phone(x) if x else "")
            df_view["email"] = df_view["email"].fillna("").map(lambda x: mask_email(x) if x else "")

        stretch(
            st.dataframe,
            df_view,
            height=460,
            hide_index=True,
            column_config={
                "card_no": "No. Kartu", "full_name": "Nama", "phone_primary": "No. HP",
                "phone_secondary": "No. HP 2", "email": "Email", "city": "Kota",
                "address": "Alamat", "zone_name": "Zona", "status": "Status",
                "reg_date": "Tgl Daftar", "updated_at": "Diperbarui",
            },
        )

        csv_export = df_show.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="📥 Download Data Bersih (CSV)",
            data=csv_export,
            file_name=f"Member_JLC_Clean_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
        )
