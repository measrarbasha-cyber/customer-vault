"""
CustomerVault - Local Customer Management Application
Backend Server supporting custom fields:
- Name
- Address
- Folio ID
- EST. Folio
- Contact Info
- 2 PDF Documents (Upload, View & Download)
- iPhone / Local Network connectivity & PWA support
"""

import sys
import os
import json
import sqlite3
import csv
import io
import re
import base64
import socket
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
import webbrowser
import threading
import time
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if sys.stdout is None:
    try:
        sys.stdout = open(os.path.join(BASE_DIR, "server.log"), "a", encoding="utf-8")
    except Exception:
        pass
if sys.stderr is None:
    try:
        sys.stderr = open(os.path.join(BASE_DIR, "server_err.log"), "a", encoding="utf-8")
    except Exception:
        pass

UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Render mounts persistent disk to /app/uploads. We store customers.db and status backup registry there
PERSISTENT_DB = os.path.join(UPLOAD_DIR, "customers.db")
DEFAULT_DB = os.path.join(BASE_DIR, "customers.db")
STATUS_BACKUP_FILE = os.path.join(UPLOAD_DIR, "client_status_registry.json")

# If persistent DB does not exist on disk, seed it from base repository DB
if not os.path.exists(PERSISTENT_DB) and os.path.exists(DEFAULT_DB):
    try:
        shutil.copyfile(DEFAULT_DB, PERSISTENT_DB)
    except Exception as e:
        print(f"Notice: Could not seed persistent DB: {e}")

# Auto-merge any new records from DEFAULT_DB into PERSISTENT_DB on startup
# so Render redeploys/restarts never lose newly committed clients.
if os.path.exists(PERSISTENT_DB) and os.path.exists(DEFAULT_DB) and os.path.abspath(PERSISTENT_DB) != os.path.abspath(DEFAULT_DB):
    try:
        _src = sqlite3.connect(DEFAULT_DB)
        _dst = sqlite3.connect(PERSISTENT_DB)
        _src_cols = [c[1] for c in _src.execute("PRAGMA table_info(customers)").fetchall()]
        _dst_cols = [c[1] for c in _dst.execute("PRAGMA table_info(customers)").fetchall()]
        _common = [c for c in _src_cols if c in _dst_cols]
        if _common:
            _existing_ids = {r[0] for r in _dst.execute("SELECT id FROM customers").fetchall()}
            _existing_folios = {(r[0] or "").strip().upper() for r in _dst.execute("SELECT folio_id FROM customers").fetchall() if r[0]}
            _col_sql = ", ".join(_common)
            _ph_sql = ", ".join(["?"] * len(_common))
            _id_idx = _common.index("id") if "id" in _common else -1
            _fol_idx = _common.index("folio_id") if "folio_id" in _common else -1
            _added = 0
            for _row in _src.execute(f"SELECT {_col_sql} FROM customers").fetchall():
                _rid = _row[_id_idx] if _id_idx >= 0 else None
                _rfol = (_row[_fol_idx] or "").strip().upper() if _fol_idx >= 0 else ""
                if (_rid is not None and _rid in _existing_ids) or (_rfol and _rfol in _existing_folios):
                    continue
                _dst.execute(f"INSERT OR IGNORE INTO customers ({_col_sql}) VALUES ({_ph_sql})", _row)
                _added += 1
            if _added:
                _dst.commit()
                print(f"Auto-merged {_added} new customer records from repo DB into persistent DB.")
        # Normalize any Windows full paths in pdf*_path to bare basenames so Linux/Render serves every PDF
        _fixed_paths = 0
        for _col in ["pdf1_path", "pdf2_path", "pdf3_path", "pdf4_path", "pdf5_path", "pdf6_path"]:
            if _col in _dst_cols:
                for _id, _val in _dst.execute(f"SELECT id, {_col} FROM customers WHERE {_col} LIKE '%\\\\%' OR {_col} LIKE '%/%'").fetchall():
                    if _val:
                        _base = _val.replace("\\", "/").rsplit("/", 1)[-1]
                        if _base and _base != _val:
                            _dst.execute(f"UPDATE customers SET {_col} = ? WHERE id = ?", (_base, _id))
                            _fixed_paths += 1
        if _fixed_paths:
            _dst.commit()
            print(f"Normalized {_fixed_paths} PDF path entries to basenames.")
        _src.close()
        _dst.close()
    except Exception as _e:
        print(f"Notice: Could not auto-merge repo DB into persistent DB: {_e}")

DB_PATH = PERSISTENT_DB if os.path.exists(PERSISTENT_DB) else DEFAULT_DB
STATIC_DIR = BASE_DIR

RENDER_API_BASE = "https://customer-vault.onrender.com/api"

def load_status_backup():
    """Loads backup dictionary of customer statuses from disk, merging persistent and local paths."""
    merged = {}
    for p in [STATUS_BACKUP_FILE, os.path.join(BASE_DIR, "client_status_registry.json")]:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data and isinstance(data, dict):
                        for k, v in data.items():
                            if k not in merged or (v in ["Completed", "Rejected"] and merged.get(k) == "Pending"):
                                merged[k] = v
            except Exception:
                pass
    return merged

def save_status_backup(cust_id, status):
    """Saves status update to persistent JSON registry on disk across all paths."""
    try:
        registry = load_status_backup()
        registry[str(cust_id)] = status
        for p in [STATUS_BACKUP_FILE, os.path.join(BASE_DIR, "client_status_registry.json")]:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(registry, f, indent=2)
            except Exception:
                pass
    except Exception as e:
        print(f"Notice: Failed to save status backup: {e}")

def sync_status_to_render_async(cust_id, status):
    """If running locally on user's system, sync status update to live Render portal in background."""
    if os.environ.get("RENDER"):
        return  # Already on Render production
    
    def _push():
        try:
            url = f"{RENDER_API_BASE}/customers/{cust_id}/status"
            payload = json.dumps({"status": status}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    print(f"[LIVE SYNC] Auto-synced ID {cust_id} status '{status}' to live website & app on Render!")
        except Exception as err:
            print(f"[LIVE SYNC NOTICE] Live Render sync for ID {cust_id}: {err}")

    threading.Thread(target=_push, daemon=True).start()

def get_local_ip():
    """Dynamically detects the local network IP address of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def create_sample_pdf(title, text):
    """Generates a valid, clean sample PDF file without any external dependencies."""
    content = f"BT /F1 20 Tf 50 720 Td ({title}) Tj /F1 12 Tf 0 -40 Td ({text}) Tj ET"
    stream = f"<< /Length {len(content)} >>\nstream\n{content}\nendstream"
    body = f"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj
4 0 obj
{stream}
endobj
5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj
xref
0 6
0000000000 65535 f 
trailer << /Root 1 0 R /Size 6 >>
startxref
450
%%EOF"""
    return body.encode('latin1')

def init_db():
    """Initializes the SQLite database with the new schema (Folio ID, EST. Folio, 2 PDFs)."""
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if table exists and has folio_id column; if old schema, upgrade it
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='customers'")
    table_exists = cursor.fetchone() is not None

    if table_exists:
        cursor.execute("PRAGMA table_info(customers)")
        columns = [row[1] for row in cursor.fetchall()]
        if "folio_id" not in columns:
            # Upgrade from older schema
            cursor.execute("DROP TABLE customers")
            table_exists = False
        elif "my_est_value" not in columns:
            cursor.execute("ALTER TABLE customers ADD COLUMN my_est_value TEXT")
        
        # Check and add pdf3, pdf4, and pdf5 columns if missing
        if "pdf3_filename" not in columns:
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf3_filename TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf3_path TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf4_filename TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf4_path TEXT")
        if "pdf5_filename" not in columns:
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf5_filename TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf5_path TEXT")
        if "pdf6_filename" not in columns:
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf6_filename TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN pdf6_path TEXT")
        if "status" not in columns:
            cursor.execute("ALTER TABLE customers ADD COLUMN status TEXT DEFAULT 'Pending'")
            cursor.execute("UPDATE customers SET status = 'Pending' WHERE status IS NULL OR status = ''")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT,
            folio_id TEXT,
            est_folio TEXT,
            my_est_value TEXT,
            contact_info TEXT,
            status TEXT DEFAULT 'Pending',
            pdf1_filename TEXT,
            pdf1_path TEXT,
            pdf2_filename TEXT,
            pdf2_path TEXT,
            pdf3_filename TEXT,
            pdf3_path TEXT,
            pdf4_filename TEXT,
            pdf4_path TEXT,
            pdf5_filename TEXT,
            pdf5_path TEXT,
            pdf6_filename TEXT,
            pdf6_path TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("SELECT COUNT(*) FROM customers")
    if cursor.fetchone()[0] == 0:
        verified_clients = [
            (
                "Miten Ashwin Mehta",
                "Flat No. 1602, 16th Floor, Vivarea Bldg A-Wing, Sane Guruji Marg, Jacob Circle, Mumbai - 400011",
                "1201170000029668",
                "₹8,00,00,000 — ₹12,00,00,000 (₹8 – ₹12 Cr)",
                "₹64,00,000 — ₹96,00,000 (8% Fee)",
                "+91 98202 22028 | miten@bellwethercapital.in | Raheja Chambers, Nariman Point",
                "Executive_Recovery_Dossier_Miten_Mehta.pdf", "Executive_Dossier_Miten_Mehta_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Miten_Mehta_8Percent.pdf"
            ),
            (
                "Dr. Sanjeev Ratnakar Phatak & Sanu Phatak",
                "1, Tejdhara Bunglows Part-II, 100ft. Road, Behind Rahul Tower, Satellite, Ahmedabad, Gujarat - 380015",
                "IN30034310432220",
                "₹4,50,00,000 — ₹6,50,00,000 (₹4.5 – ₹6.5 Cr)",
                "₹36,00,000 — ₹52,00,000 (8% Fee)",
                "+91 94263 11101 | sanjeevphatak@hotmail.com | Director, Vijayratna Diabetes Centre",
                "Executive_Recovery_Dossier_Dr_Phatak.pdf", "Executive_Dossier_Dr_Sanjeev_Phatak_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Dr_Sanjeev_Phatak_8Percent.pdf"
            ),
            (
                "T. Syed Kabiruddin & I. Syed Ameeruddin",
                "No. 93-A & No. 100, Weavers Street, Hosur, Krishnagiri District, Tamil Nadu - 635109",
                "IN30192630460531 / IN30192630460611",
                "₹1,20,00,000 — ₹1,60,00,000 (₹1.2 – ₹1.6 Cr)",
                "₹9,60,000 — ₹12,80,000 (8% Fee)",
                "+91 94430 58881 (Shiv Fancy) | 04344-241050 (Mk Paper Cups) | Weavers St",
                "Executive_Recovery_Dossier_Syed_Family.pdf", "Executive_Dossier_Syed_Family_Hosur_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Syed_Family_Hosur_8Percent.pdf"
            ),
            (
                "Shri S. Yugandhar",
                "38-5, 1st Floor, Ramaling Jothi Nagar, II Cross, Ramanathapuram, Coimbatore, Tamil Nadu - 641045",
                "1202300000104144",
                "₹85,00,000 — ₹1,15,00,000 (₹85L – ₹1.15 Cr)",
                "₹6,80,000 — ₹9,20,000 (8% Fee)",
                "+91 99655 11562 (Balu Decorators) | 0422-4351562 | Ramanathapuram",
                "Executive_Recovery_Dossier_S_Yugandhar.pdf", "Executive_Dossier_S_Yugandhar_Coimbatore_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_S_Yugandhar_Coimbatore_8Percent.pdf"
            ),
            (
                "Smt. B. Malarvizhi",
                "No. 42, Ramakannu Street, Cheyyar, Thiruvannamalai District, Tamil Nadu - 604407",
                "IN30039416574182",
                "₹52,00,000 — ₹67,00,000 (₹52L – ₹67L)",
                "₹7,80,000 — ₹10,05,000 (15% Fee)",
                "+91 99653 05105 (Bringi Office) | +91 92400 30806 (My Kalyan) | Cheyyar",
                "Digital_Advisory_Dossier_B_Malarvizhi.pdf", "Digital_Advisory_B_Malarvizhi_Astral.pdf",
                "IEPF_Service_Agreement_15Percent.pdf", "IEPF_Service_Agreement_B_Malarvizhi_15Percent.pdf"
            ),
            (
                "Shri Anuj S. Mahruwala",
                "83-387, Saraswati Nagar Society, Near Azad Society, Himmatlal Park, Ambawadi, Ahmedabad, Gujarat - 380015",
                "IN30246110034580",
                "₹1,50,00,000 — ₹2,20,00,000 (₹1.5 – ₹2.2 Cr)",
                "₹12,00,000 — ₹17,60,000 (8% Fee)",
                "079-4938 5496 | Ambawadi Society Office | Speed Post AD",
                "Executive_Recovery_Dossier_Anuj_Mahruwala.pdf", "Executive_Dossier_Anuj_Mahruwala_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Anuj_Mahruwala_8Percent.pdf"
            ),
            (
                "Ramkant Gangaram Walke & Rajani Walke",
                "Flat No. 506, D-Wing, Akruti Orchid Park, Sakinaka, Andheri East, Mumbai, Maharashtra - 400072",
                "IN30068510351403 / IN30068510351569",
                "₹2,20,00,000 — ₹3,00,00,000 (₹2.2 – ₹3.0 Cr)",
                "₹17,60,000 — ₹24,00,000 (8% Fee)",
                "Akruti Orchid Park CHS Admin | Sakinaka, Andheri East | Speed Post AD",
                "Executive_Recovery_Dossier_Ramkant_Walke.pdf", "Executive_Dossier_Ramkant_Walke_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Ramkant_Walke_8Percent.pdf"
            ),
            (
                "Yusuf Kadir Malgundkar & Sayeeda Malgundkar",
                "Zia Apts, 501, 5th Floor, B-Wing, 264 Bellasis Road, Mumbai Central, Mumbai, Maharashtra - 400008",
                "IN30075711147162",
                "₹1,20,00,000 — ₹1,80,00,000 (₹1.2 – ₹1.8 Cr)",
                "₹9,60,000 — ₹14,40,000 (8% Fee)",
                "Zia Apartments Society Office | 264 Bellasis Rd | Speed Post AD",
                "Executive_Recovery_Dossier_Yusuf_Malgundkar.pdf", "Executive_Dossier_Yusuf_Malgundkar_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Yusuf_Malgundkar_8Percent.pdf"
            ),
            (
                "Smt. Rajeshwari Gopalan",
                "50/5, New No. 32, 3rd Floor, Giri Road, T. Nagar, Chennai, Tamil Nadu - 600017",
                "IN30131320619201",
                "₹50,00,000 — ₹75,00,000 (₹50L – ₹75L)",
                "₹4,00,000 — ₹6,00,000 (8% Fee)",
                "+91 98408 18454 (Hotel Nandini Palace, Giri Rd) | T. Nagar, Chennai",
                "Executive_Recovery_Dossier_Rajeshwari_Gopalan.pdf", "Executive_Dossier_Rajeshwari_Gopalan_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Rajeshwari_Gopalan_8Percent.pdf"
            ),
            (
                "Smt. Bhawari Bai",
                "Old No. 86, New No. 26, Rasappa Chetty Street, 2nd Floor, Wall Tax Road, Park Town, Chennai, Tamil Nadu - 600003",
                "IN30163740669134",
                "₹40,00,000 — ₹60,00,000 (₹40L – ₹60L)",
                "₹3,20,000 — ₹4,80,000 (8% Fee)",
                "+91 94444 94565 / 044-4855 2102 (Durga Handicrafts) | Opp Kandaswami Kovil",
                "Executive_Recovery_Dossier_Bhawari_Bai.pdf", "Executive_Dossier_Bhawari_Bai_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Bhawari_Bai_8Percent.pdf"
            ),
            (
                "Rameshkumar & Kishorkumar Pansuriya (c/o Dr. M. V. Pansuriya)",
                "49, Shubham Residency, Opp. Rajlaxmi Park, Moti Baug, Junagadh, Gujarat - 362001",
                "IN30220110523394 / IN30220110703814",
                "₹3,50,00,000 — ₹5,00,00,000 (₹3.5 – ₹5.0 Cr)",
                "₹28,00,000 — ₹40,00,000 (8% Fee)",
                "+91 99250 79009 (Doctor Mobile) | 0285-2628301 | Pansuriya Nidan Kendra, Moti Baug",
                "Executive_Recovery_Dossier_Pansuriya_Junagadh.pdf", "Executive_Dossier_Pansuriya_Junagadh_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Pansuriya_Junagadh_8Percent.pdf"
            ),
            (
                "Kavish Sarawgi (Kavish Kumar Gadia)",
                "Tower-A, Flat 201, Bestech Park View Spa, Near DPS Primary School, Sector 47, Gurgaon, Haryana - 122002",
                "IN30154918973633",
                "₹1,50,00,000 — ₹2,20,00,000 (₹1.5 – ₹2.2 Cr)",
                "₹12,00,00,000 — ₹17,60,000 (8% Fee)",
                "kavish@stones2milestones.com | admin@stones2milestones.com | CEO, Stones2Milestones",
                "Executive_Recovery_Dossier_Kavish_Sarawgi.pdf", "Executive_Dossier_Kavish_Sarawgi_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Kavish_Sarawgi_8Percent.pdf"
            ),
            (
                "Pramod Kumar Garodia & Sajjan Garodia",
                "Sanitary Sales Corporation, G-5 Narsaria Tower, Opp. Lalpur Thana, H.B. Road, Ranchi, Jharkhand - 834001",
                "IN30051311165733",
                "₹1,80,00,000 — ₹2,50,00,000 (₹1.8 – ₹2.5 Cr)",
                "₹14,40,00,000 — ₹20,00,000 (8% Fee)",
                "+91 93341 44844 | +91 7942703516 | Sanitary Sales Corporation (BNI Ranchi)",
                "Executive_Recovery_Dossier_Pramod_Garodia.pdf", "Executive_Dossier_Pramod_Garodia_Ranchi_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Pramod_Garodia_Ranchi_8Percent.pdf"
            ),
            (
                "Dr. Lenin Pinnamaneni",
                "Road No-10, Plot No-30, Dhanlakshmi Society, Mahindra Hills, Secunderabad / Hyderabad, Telangana - 500026",
                "IN30182010040634",
                "₹80,00,000 — ₹1,20,00,000 (₹80L – ₹1.20 Cr)",
                "₹6,40,000 — ₹9,60,000 (8% Fee)",
                "+1 (936) 876-5719 | Fax: +1 (936) 876-3308 | Pineywoods Diagnostic Clinic, TX, USA",
                "Executive_Recovery_Dossier_Dr_Lenin_Pinnamaneni.pdf", "Executive_Dossier_Dr_Lenin_Pinnamaneni_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Dr_Lenin_Pinnamaneni_8Percent.pdf"
            ),
            (
                "Naniklal Bhatia / Shyam Bhatia (Chartered Accountants)",
                "Bhatia Bhawan, 20 Jairampur Colony, Main Road, Indore, Madhya Pradesh - 452004",
                "IN30048411367040",
                "₹3,00,00,000 — ₹4,20,00,000 (₹3.0 – ₹4.2 Cr)",
                "₹24,00,000 — ₹33,60,000 (8% Fee)",
                "+91 98260 82720 | +91 94250 57953 | Shyam Bhatia & Company (Chartered Accountants)",
                "Executive_Recovery_Dossier_Naniklal_Bhatia.pdf", "Executive_Dossier_Naniklal_Bhatia_Indore_Astral.pdf",
                "IEPF_Service_Agreement_8Percent.pdf", "IEPF_Service_Agreement_Naniklal_Bhatia_Indore_8Percent.pdf"
            )
        ]

        cursor.executemany("""
            INSERT INTO customers (
                name, address, folio_id, est_folio, my_est_value, contact_info,
                pdf1_filename, pdf1_path, pdf2_filename, pdf2_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, verified_clients)
        conn.commit()

    # Apply saved status registry backup if available
    backup = load_status_backup()
    if backup:
        for cid_str, stat in backup.items():
            try:
                cid = int(cid_str)
                cursor.execute("UPDATE customers SET status = ? WHERE id = ?", (stat, cid))
            except Exception:
                pass
        conn.commit()

        if os.path.exists(DEFAULT_DB) and DEFAULT_DB != DB_PATH:
            try:
                d_conn = sqlite3.connect(DEFAULT_DB)
                d_cur = d_conn.cursor()
                for cid_str, stat in backup.items():
                    try:
                        d_cur.execute("UPDATE customers SET status = ? WHERE id = ?", (stat, int(cid_str)))
                    except Exception:
                        pass
                d_conn.commit()
                d_conn.close()
            except Exception:
                pass

    conn.close()

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def sanitize_filename(filename):
    return re.sub(r'[^a-zA-Z0-9_.-]', '_', filename)

def save_uploaded_file(prefix, file_obj):
    """Saves a base64 encoded PDF payload to disk."""
    if not file_obj or not isinstance(file_obj, dict):
        return None, None
    raw_name = file_obj.get("filename", "document.pdf")
    b64_data = file_obj.get("data")
    if not b64_data:
        return None, None

    # Strip data URL header if present (e.g. data:application/pdf;base64,...)
    if "," in b64_data:
        b64_data = b64_data.split(",", 1)[1]

    try:
        decoded_bytes = base64.b64decode(b64_data)
        safe_name = sanitize_filename(raw_name)
        disk_filename = f"{prefix}_{int(time.time())}_{safe_name}"
        file_path = os.path.join(UPLOAD_DIR, disk_filename)
        with open(file_path, "wb") as f:
            f.write(decoded_bytes)
        return raw_name, disk_filename
    except Exception as e:
        print(f"Error saving uploaded file {raw_name}: {e}")
        return None, None

class CustomerHandler(BaseHTTPRequestHandler):
    current_port = 5000

    def _get_allowed_origin(self):
        origin = self.headers.get("Origin", "").strip()
        raw = os.environ.get("ALLOWED_ORIGINS", "https://customer-vault.onrender.com,http://localhost:5000,http://127.0.0.1:5000")
        allowed = [o.strip() for o in raw.split(",") if o.strip()]
        if origin and origin in allowed:
            return origin
        return allowed[0] if allowed else "http://localhost:5000"

    def _set_headers(self, status=200, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", self._get_allowed_origin())
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()

    def do_OPTIONS(self):
        self._set_headers(204)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # Static assets (UI) - explicitly no-cache so browsers always get the latest build
        if path == "/" or path == "/index.html":
            file_path = os.path.join(STATIC_DIR, "index.html")
            if os.path.exists(file_path):
                with open(file_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(content)
                return

        # Web App Manifest & Service Worker (Android & iOS PWA)
        if path == "/manifest.json":
            file_path = os.path.join(STATIC_DIR, "manifest.json")
            if os.path.exists(file_path):
                with open(file_path, "rb") as f:
                    content = f.read()
                self._set_headers(200, "application/manifest+json")
                self.wfile.write(content)
                return

        if path.startswith("/sw.js"):
            file_path = os.path.join(STATIC_DIR, "sw.js")
            if os.path.exists(file_path):
                with open(file_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(content)
                return

        # App Icons & Logo
        if path.startswith("/icons/") or path == "/favicon.ico":
            filename = os.path.basename(path)
            file_path = os.path.join(STATIC_DIR, "icons", filename)
            if os.path.exists(file_path):
                ext = filename.split(".")[-1].lower()
                mime = "image/png" if ext == "png" else ("image/jpeg" if ext in ["jpg", "jpeg"] else "image/x-icon")
                with open(file_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(content)
                return

        # Network Info for iPhone / Mobile connection
        if path == "/api/network-info":
            local_ip = get_local_ip()
            port = getattr(self.server, "actual_port", 5000)
            data = {
                "local_ip": local_ip,
                "port": port,
                "mobile_url": f"http://{local_ip}:{port}"
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(data).encode("utf-8"))
            return

        # Direct static serving of uploads folder (/uploads/<path> e.g. PDFs, proof cards)
        if path.startswith("/uploads/"):
            rel_path = path[len("/uploads/"):].strip("/")
            candidate_paths = [
                os.path.join(UPLOAD_DIR, rel_path),
                os.path.join(BASE_DIR, "uploads", rel_path)
            ]
            file_path = None
            for cp in candidate_paths:
                if os.path.exists(cp) and os.path.isfile(cp):
                    file_path = cp
                    break
            
            if file_path:
                ext = file_path.split(".")[-1].lower()
                mime = "application/pdf" if ext == "pdf" else ("image/png" if ext == "png" else ("image/jpeg" if ext in ["jpg", "jpeg"] else "application/octet-stream"))
                try:
                    with open(file_path, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Expires", "0")
                    self.send_header("Content-Disposition", f'inline; filename="{os.path.basename(file_path)}"')
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(content)
                    return
                except Exception as e:
                    self._set_headers(500)
                    self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
                    return
            else:
                self._set_headers(404)
                self.wfile.write(json.dumps({"error": f"File '{rel_path}' not found in uploads"}).encode("utf-8"))
                return

        # View / Download uploaded PDF document
        if path.startswith("/api/documents/"):
            filename = os.path.basename(path.replace("/api/documents/", ""))
            candidate_paths = [
                os.path.join(UPLOAD_DIR, filename),
                os.path.join(BASE_DIR, "uploads", filename)
            ]
            file_path = None
            for cp in candidate_paths:
                if os.path.exists(cp) and os.path.isfile(cp):
                    file_path = cp
                    break
            
            if file_path:
                try:
                    with open(file_path, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Expires", "0")
                    # 'inline' allows iPhone Safari and desktop browsers to preview the PDF directly
                    self.send_header("Content-Disposition", f'inline; filename="{filename}"')
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(content)
                    return
                except Exception as e:
                    self._set_headers(500)
                    self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
                    return
            else:
                self._set_headers(404, "text/plain")
                self.wfile.write(b"PDF document not found")
                return

        # Stats summary endpoint (All, Pending, Completed, Rejected)
        if path == "/api/customers/stats":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT status, COUNT(*) FROM customers GROUP BY status")
            counts = {r[0]: r[1] for r in cursor.fetchall()}
            cursor.execute("SELECT COUNT(*) FROM customers")
            total = cursor.fetchone()[0]
            conn.close()
            data = {
                "all": total,
                "pending": counts.get("Pending", 0),
                "completed": counts.get("Completed", 0),
                "rejected": counts.get("Rejected", 0)
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(data).encode("utf-8"))
            return

        # Status registry endpoint (complete status dictionary)
        if path == "/api/status-registry":
            self._set_headers(200)
            self.wfile.write(json.dumps(load_status_backup()).encode("utf-8"))
            return

        # Search / List customers (with optional ?status=Pending|Completed|Rejected|All)
        if path == "/api/customers":
            search_query = query.get("q", [""])[0].strip()
            status_filter = query.get("status", [""])[0].strip().capitalize()
            conn = get_db()
            cursor = conn.cursor()
            
            where_clauses = []
            params = []
            
            if status_filter and status_filter != "All":
                where_clauses.append("status = ?")
                params.append(status_filter)
                
            if search_query:
                clean_id_q = search_query.lstrip("#")
                if clean_id_q.lower().startswith("vid-"):
                    clean_id_q = clean_id_q[4:]
                term = f"%{search_query}%"
                where_clauses.append("(CAST(id AS TEXT) = ? OR name LIKE ? OR folio_id LIKE ? OR est_folio LIKE ? OR my_est_value LIKE ? OR contact_info LIKE ? OR address LIKE ?)")
                params.extend([clean_id_q, term, term, term, term, term, term])
                
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            
            if search_query:
                sql = f"""
                    SELECT * FROM customers 
                    {where_sql}
                    ORDER BY 
                        CASE WHEN CAST(id AS TEXT) = ? THEN 0 WHEN name LIKE ? THEN 1 WHEN folio_id LIKE ? THEN 2 ELSE 3 END,
                        name ASC
                """
                params.extend([clean_id_q, f"{search_query}%", f"{search_query}%"])
            else:
                sql = f"SELECT * FROM customers {where_sql} ORDER BY name ASC"
                
            cursor.execute(sql, params)
            rows = [dict(row) for row in cursor.fetchall()]
            conn.close()
            
            self._set_headers(200)
            self.wfile.write(json.dumps(rows).encode("utf-8"))
            return

        # Get single customer
        if path.startswith("/api/customers/"):
            try:
                cust_id = int(path.split("/")[3])
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM customers WHERE id = ?", (cust_id,))
                row = cursor.fetchone()
                conn.close()
                if row:
                    self._set_headers(200)
                    self.wfile.write(json.dumps(dict(row)).encode("utf-8"))
                else:
                    self._set_headers(404)
                    self.wfile.write(json.dumps({"error": "Customer not found"}).encode("utf-8"))
            except ValueError:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Invalid ID"}).encode("utf-8"))
            return

        # Export customers to Excel / CSV
        if path == "/api/export/csv":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, status, name, folio_id, est_folio, my_est_value, contact_info, address, 
                       pdf1_filename, pdf2_filename, pdf3_filename, pdf4_filename, pdf5_filename, pdf6_filename, created_at 
                FROM customers ORDER BY name ASC
            """)
            rows = cursor.fetchall()
            conn.close()

            output = io.StringIO()
            output.write('\ufeff') # UTF-8 BOM for Excel
            writer = csv.writer(output)
            writer.writerow(["ID", "Status", "Name", "Folio ID", "EST. Folio", "My Est. Value", "Contact Info", "Address", "PDF 1 (Dossier)", "PDF 2 (Agreement)", "PDF 3 (Call Playbook EN)", "PDF 4 (Call Playbook Regional)", "PDF 5 (Share Audit & Trust Dossier)", "PDF 6 (Statutory IEPF Notice & Recovery Guide)", "Created At"])
            for row in rows:
                writer.writerow(list(row))

            csv_data = output.getvalue().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="customers_export.csv"')
            self.send_header("Content-Length", str(len(csv_data)))
            self.end_headers()
            self.wfile.write(csv_data)
            return

        self._set_headers(404)
        self.wfile.write(json.dumps({"error": "Not Found"}).encode("utf-8"))

    def do_POST(self):
        # Quick status update endpoint: POST /api/customers/<id>/status
        if re.match(r"^/api/customers/\d+/status$", self.path):
            try:
                cust_id = int(self.path.split("/")[3])
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))
                new_status = data.get("status", "").strip().capitalize()
                if new_status not in ["Pending", "Completed", "Rejected"]:
                    self._set_headers(400)
                    self.wfile.write(json.dumps({"error": "Status must be Pending, Completed, or Rejected"}).encode("utf-8"))
                    return
                
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("UPDATE customers SET status = ? WHERE id = ?", (new_status, cust_id))
                conn.commit()
                cursor.execute("SELECT * FROM customers WHERE id = ?", (cust_id,))
                row = cursor.fetchone()
                conn.close()

                # Persist to disk backup, sync base DB, and push to Render live
                save_status_backup(cust_id, new_status)
                sync_status_to_render_async(cust_id, new_status)
                if os.path.exists(DEFAULT_DB) and DEFAULT_DB != DB_PATH:
                    try:
                        d_conn = sqlite3.connect(DEFAULT_DB)
                        d_cur = d_conn.cursor()
                        d_cur.execute("UPDATE customers SET status = ? WHERE id = ?", (new_status, cust_id))
                        d_conn.commit()
                        d_conn.close()
                    except Exception:
                        pass

                if row:
                    self._set_headers(200)
                    self.wfile.write(json.dumps(dict(row)).encode("utf-8"))
                else:
                    self._set_headers(404)
                    self.wfile.write(json.dumps({"error": "Customer not found"}).encode("utf-8"))
            except Exception as e:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
            return

        # Bulk status sync endpoint: POST /api/status-sync
        if self.path == "/api/status-sync":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))
                incoming_reg = data.get("registry", {})
                conn = get_db()
                cursor = conn.cursor()
                updated_count = 0
                for cid_str, stat in incoming_reg.items():
                    stat = str(stat).strip().capitalize()
                    if stat in ["Pending", "Completed", "Rejected"]:
                        try:
                            cid = int(cid_str)
                            cursor.execute("UPDATE customers SET status = ? WHERE id = ?", (stat, cid))
                            save_status_backup(cid, stat)
                            updated_count += 1
                        except Exception:
                            pass
                conn.commit()
                conn.close()
                self._set_headers(200)
                self.wfile.write(json.dumps({"success": True, "updated": updated_count, "total": len(load_status_backup())}).encode("utf-8"))
                return
            except Exception as e:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
                return

        if self.path == "/api/customers":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode("utf-8"))
                name = data.get("name", "").strip()
                if not name:
                    self._set_headers(400)
                    self.wfile.write(json.dumps({"error": "Name is required"}).encode("utf-8"))
                    return

                address = data.get("address", "").strip()
                folio_id = data.get("folio_id", "").strip()
                est_folio = data.get("est_folio", "").strip()
                my_est_value = data.get("my_est_value", "").strip()
                contact_info = data.get("contact_info", "").strip()
                status = data.get("status", "Pending").strip().capitalize() or "Pending"
                if status not in ["Pending", "Completed", "Rejected"]:
                    status = "Pending"

                # Handle PDF 1, 2, 3, 4, 5, 6 uploads
                pdf1_name, pdf1_file = save_uploaded_file("pdf1", data.get("pdf1"))
                pdf2_name, pdf2_file = save_uploaded_file("pdf2", data.get("pdf2"))
                pdf3_name, pdf3_file = save_uploaded_file("pdf3", data.get("pdf3"))
                pdf4_name, pdf4_file = save_uploaded_file("pdf4", data.get("pdf4"))
                pdf5_name, pdf5_file = save_uploaded_file("pdf5", data.get("pdf5"))
                pdf6_name, pdf6_file = save_uploaded_file("pdf6", data.get("pdf6"))

                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO customers (
                        name, address, folio_id, est_folio, my_est_value, contact_info, status,
                        pdf1_filename, pdf1_path, pdf2_filename, pdf2_path,
                        pdf3_filename, pdf3_path, pdf4_filename, pdf4_path,
                        pdf5_filename, pdf5_path, pdf6_filename, pdf6_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (name, address, folio_id, est_folio, my_est_value, contact_info, status,
                      pdf1_name, pdf1_file, pdf2_name, pdf2_file,
                      pdf3_name, pdf3_file, pdf4_name, pdf4_file,
                      pdf5_name, pdf5_file, pdf6_name, pdf6_file))
                new_id = cursor.lastrowid
                conn.commit()

                cursor.execute("SELECT * FROM customers WHERE id = ?", (new_id,))
                new_row = dict(cursor.fetchone())
                conn.close()

                self._set_headers(201)
                self.wfile.write(json.dumps(new_row).encode("utf-8"))
            except Exception as e:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
            return

        self._set_headers(404)
        self.wfile.write(json.dumps({"error": "Not Found"}).encode("utf-8"))

    def do_PUT(self):
        if self.path.startswith("/api/customers/"):
            try:
                cust_id = int(self.path.split("/")[3])
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))

                name = data.get("name", "").strip()
                if not name:
                    self._set_headers(400)
                    self.wfile.write(json.dumps({"error": "Name cannot be empty"}).encode("utf-8"))
                    return

                address = data.get("address", "").strip()
                folio_id = data.get("folio_id", "").strip()
                est_folio = data.get("est_folio", "").strip()
                my_est_value = data.get("my_est_value", "").strip()
                contact_info = data.get("contact_info", "").strip()

                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM customers WHERE id = ?", (cust_id,))
                existing = cursor.fetchone()
                if not existing:
                    conn.close()
                    self._set_headers(404)
                    self.wfile.write(json.dumps({"error": "Customer not found"}).encode("utf-8"))
                    return

                pdf1_name = existing["pdf1_filename"]
                pdf1_file = existing["pdf1_path"]
                pdf2_name = existing["pdf2_filename"]
                pdf2_file = existing["pdf2_path"]
                pdf3_name = existing["pdf3_filename"] if "pdf3_filename" in existing.keys() else None
                pdf3_file = existing["pdf3_path"] if "pdf3_path" in existing.keys() else None
                pdf4_name = existing["pdf4_filename"] if "pdf4_filename" in existing.keys() else None
                pdf4_file = existing["pdf4_path"] if "pdf4_path" in existing.keys() else None
                pdf5_name = existing["pdf5_filename"] if "pdf5_filename" in existing.keys() else None
                pdf5_file = existing["pdf5_path"] if "pdf5_path" in existing.keys() else None
                pdf6_name = existing["pdf6_filename"] if "pdf6_filename" in existing.keys() else None
                pdf6_file = existing["pdf6_path"] if "pdf6_path" in existing.keys() else None

                # PDF 1
                if data.get("pdf1"):
                    new_n, new_f = save_uploaded_file(f"c{cust_id}_p1", data.get("pdf1"))
                    if new_f:
                        pdf1_name, pdf1_file = new_n, new_f
                elif data.get("pdf1_delete"):
                    pdf1_name, pdf1_file = None, None

                # PDF 2
                if data.get("pdf2"):
                    new_n2, new_f2 = save_uploaded_file(f"c{cust_id}_p2", data.get("pdf2"))
                    if new_f2:
                        pdf2_name, pdf2_file = new_n2, new_f2
                elif data.get("pdf2_delete"):
                    pdf2_name, pdf2_file = None, None

                # PDF 3
                if data.get("pdf3"):
                    new_n3, new_f3 = save_uploaded_file(f"c{cust_id}_p3", data.get("pdf3"))
                    if new_f3:
                        pdf3_name, pdf3_file = new_n3, new_f3
                elif data.get("pdf3_delete"):
                    pdf3_name, pdf3_file = None, None

                # PDF 4
                if data.get("pdf4"):
                    new_n4, new_f4 = save_uploaded_file(f"c{cust_id}_p4", data.get("pdf4"))
                    if new_f4:
                        pdf4_name, pdf4_file = new_n4, new_f4
                elif data.get("pdf4_delete"):
                    pdf4_name, pdf4_file = None, None

                # PDF 5
                if data.get("pdf5"):
                    new_n5, new_f5 = save_uploaded_file(f"c{cust_id}_p5", data.get("pdf5"))
                    if new_f5:
                        pdf5_name, pdf5_file = new_n5, new_f5
                elif data.get("pdf5_delete"):
                    pdf5_name, pdf5_file = None, None

                # PDF 6
                if data.get("pdf6"):
                    new_n6, new_f6 = save_uploaded_file(f"c{cust_id}_p6", data.get("pdf6"))
                    if new_f6:
                        pdf6_name, pdf6_file = new_n6, new_f6
                elif data.get("pdf6_delete"):
                    pdf6_name, pdf6_file = None, None

                status = data.get("status")
                if status:
                    status = status.strip().capitalize()
                    if status not in ["Pending", "Completed", "Rejected"]:
                        status = "Pending"
                else:
                    status = existing["status"] if "status" in existing.keys() and existing["status"] else "Pending"

                cursor.execute("""
                    UPDATE customers 
                    SET name = ?, address = ?, folio_id = ?, est_folio = ?, my_est_value = ?, contact_info = ?, status = ?,
                        pdf1_filename = ?, pdf1_path = ?, pdf2_filename = ?, pdf2_path = ?,
                        pdf3_filename = ?, pdf3_path = ?, pdf4_filename = ?, pdf4_path = ?,
                        pdf5_filename = ?, pdf5_path = ?, pdf6_filename = ?, pdf6_path = ?
                    WHERE id = ?
                """, (name, address, folio_id, est_folio, my_est_value, contact_info, status,
                      pdf1_name, pdf1_file, pdf2_name, pdf2_file,
                      pdf3_name, pdf3_file, pdf4_name, pdf4_file,
                      pdf5_name, pdf5_file, pdf6_name, pdf6_file, cust_id))
                conn.commit()

                cursor.execute("SELECT * FROM customers WHERE id = ?", (cust_id,))
                updated_row = dict(cursor.fetchone())
                conn.close()

                if status:
                    save_status_backup(cust_id, status)
                    sync_status_to_render_async(cust_id, status)
                if os.path.exists(DEFAULT_DB) and DEFAULT_DB != DB_PATH:
                    try:
                        d_conn = sqlite3.connect(DEFAULT_DB)
                        d_cur = d_conn.cursor()
                        d_cur.execute("UPDATE customers SET status = ? WHERE id = ?", (status, cust_id))
                        d_conn.commit()
                        d_conn.close()
                    except Exception:
                        pass

                self._set_headers(200)
                self.wfile.write(json.dumps(updated_row).encode("utf-8"))
            except Exception as e:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
            return

        self._set_headers(404)
        self.wfile.write(json.dumps({"error": "Not Found"}).encode("utf-8"))

    def do_DELETE(self):
        if self.path.startswith("/api/customers/"):
            try:
                cust_id = int(self.path.split("/")[3])
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM customers WHERE id = ?", (cust_id,))
                row = cursor.fetchone()
                if row:
                    for key in ["pdf1_path", "pdf2_path", "pdf3_path", "pdf4_path", "pdf5_path", "pdf6_path"]:
                        if key in row.keys() and row[key]:
                            fp = os.path.join(UPLOAD_DIR, row[key])
                            if os.path.exists(fp):
                                try:
                                    os.remove(fp)
                                except Exception:
                                    pass

                cursor.execute("DELETE FROM customers WHERE id = ?", (cust_id,))
                deleted = cursor.rowcount > 0
                conn.commit()
                conn.close()

                if deleted:
                    self._set_headers(200)
                    self.wfile.write(json.dumps({"success": True, "deleted_id": cust_id}).encode("utf-8"))
                else:
                    self._set_headers(404)
                    self.wfile.write(json.dumps({"error": "Customer not found"}).encode("utf-8"))
            except Exception as e:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
            return

        self._set_headers(404)
        self.wfile.write(json.dumps({"error": "Not Found"}).encode("utf-8"))

    def log_message(self, format, *args):
        return

def run_server(port=5000, auto_open=True):
    init_db()
    # Bind to 0.0.0.0 so iPhone / Mobile on same Wi-Fi can connect
    server_address = ("0.0.0.0", port)
    
    httpd = None
    actual_port = port
    for p in range(port, port + 10):
        try:
            httpd = HTTPServer(server_address, CustomerHandler)
            actual_port = p
            break
        except OSError:
            server_address = ("0.0.0.0", p + 1)
            continue
            
    if not httpd:
        print(f"Error: Could not bind server to ports {port}-{port+9}.")
        sys.exit(1)

    httpd.actual_port = actual_port
    local_ip = get_local_ip()

    print("=" * 65)
    print("  CustomerVault Server Active!")
    print(f"  > PC / Local:    http://localhost:{actual_port}")
    print(f"  > iPhone / WiFi: http://{local_ip}:{actual_port}")
    print("=" * 65)
    print("  Connect your iPhone to the same Wi-Fi, open Safari, and visit")
    print(f"  http://{local_ip}:{actual_port} or scan the on-screen QR code.")
    print("=" * 65)

    if auto_open:
        def open_browser():
            time.sleep(0.8)
            webbrowser.open(f"http://localhost:{actual_port}")
        threading.Thread(target=open_browser, daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server gracefully...")
        httpd.server_close()

if __name__ == "__main__":
    auto_open = "--no-browser" not in sys.argv
    port = int(os.environ.get("PORT", 5001))
    for arg in sys.argv:
        if arg.startswith("--port="):
            try:
                port = int(arg.split("=")[1])
            except ValueError:
                pass
    run_server(port=port, auto_open=auto_open)
