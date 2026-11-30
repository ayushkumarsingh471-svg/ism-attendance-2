import os
import io
import re
import base64
import calendar
from datetime import datetime, date
import pandas as pd
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, FileResponse
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

app = FastAPI(title="ISM Attendance ERP - Final Full Edition")

# Base directory path for Vercel & Local compatibility
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# --- VERCEL MAGIC FIX: LAZY ENGINE WRAPPER ---
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres.parhsaqmmmiyojwkhsrn:%40fr3rdEyp.%2B%25ug%3D@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

class VercelSafeEngine:
    def __init__(self, url):
        self.url = url
        self._engine = None

    @property
    def engine(self):
        if self._engine is None:
            self._engine = create_engine(self.url, pool_pre_ping=True, poolclass=NullPool)
        return self._engine

    def begin(self):
        return self.engine.begin()

engine = VercelSafeEngine(DATABASE_URL)
# ----------------------------------------------

def init_master_db():
    try:
        with engine.begin() as conn:
            conn.execute(text('''
                CREATE TABLE IF NOT EXISTS master_users (
                    username TEXT PRIMARY KEY, 
                    password TEXT
                )
            '''))
    except Exception as e:
        print("Master DB init error:", e)

def get_safe_prefix(uid):
    clean = "".join(c for c in str(uid) if c.isalnum() or c == '_').lower()
    if not clean or clean[0].isdigit():
        clean = "u_" + clean
    return clean

def sort_students_safely(students):
    def safe_roll_key(s):
        try:
            return int(''.join(filter(str.isdigit, str(s[2]))))
        except Exception:
            return str(s[2])
    return sorted(students, key=safe_roll_key)

def init_tenant_db(user_id):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"
    t_details = f"{safe_uid}_student_details"
    t_leaves = f"{safe_uid}_leaves"
    t_results = f"{safe_uid}_results"

    with engine.begin() as conn:
        conn.execute(text(f'CREATE TABLE IF NOT EXISTS {t_students} (id SERIAL PRIMARY KEY, reg_no TEXT UNIQUE, roll_no TEXT, name TEXT)'))
        conn.execute(text(f'CREATE TABLE IF NOT EXISTS {t_subjects} (id SERIAL PRIMARY KEY, subject_name TEXT UNIQUE)'))
        conn.execute(text(f'CREATE TABLE IF NOT EXISTS {t_attendance} (id SERIAL PRIMARY KEY, student_id INTEGER, subject_id INTEGER, date TEXT, status TEXT, UNIQUE(student_id, subject_id, date))'))
        conn.execute(text(f'CREATE TABLE IF NOT EXISTS {t_settings} (key TEXT PRIMARY KEY, value TEXT)'))
        conn.execute(text(f'''CREATE TABLE IF NOT EXISTS {t_details} (
            reg_no TEXT PRIMARY KEY,
            email TEXT,
            contact TEXT,
            parent_name TEXT,
            parent_contact TEXT,
            res_type TEXT,
            photo_data TEXT
        )'''))
        conn.execute(text(f'''CREATE TABLE IF NOT EXISTS {t_leaves} (
            id SERIAL PRIMARY KEY,
            reg_no TEXT,
            student_name TEXT,
            leave_type TEXT,
            subject TEXT,
            from_date TEXT,
            to_date TEXT,
            reason TEXT,
            status TEXT DEFAULT 'Pending',
            faculty_remark TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            document_data TEXT DEFAULT ''
        )'''))
        conn.execute(text(f'''CREATE TABLE IF NOT EXISTS {t_results} (
            id SERIAL PRIMARY KEY,
            reg_no TEXT,
            result_type TEXT,
            file_data TEXT,
            UNIQUE(reg_no, result_type)
        )'''))

        try:
            conn.execute(text(f'ALTER TABLE {t_details} ADD COLUMN IF NOT EXISTS photo_data TEXT'))
        except Exception:
            pass

        try:
            conn.execute(text(f'ALTER TABLE {t_leaves} ADD COLUMN IF NOT EXISTS subject TEXT'))
            conn.execute(text(f'ALTER TABLE {t_leaves} ADD COLUMN IF NOT EXISTS faculty_remark TEXT DEFAULT \'\''))
            conn.execute(text(f'ALTER TABLE {t_leaves} ADD COLUMN IF NOT EXISTS created_at TEXT DEFAULT \'\''))
            conn.execute(text(f'ALTER TABLE {t_leaves} ADD COLUMN IF NOT EXISTS document_data TEXT DEFAULT \'\''))
        except Exception:
            pass

        res = conn.execute(text(f"SELECT COUNT(*) FROM {t_subjects}")).fetchone()[0]
        if res == 0:
            for sub in ['SAD', 'PST&PC', 'NT', 'BE', 'OS&UNIX LAB', 'PROG IN C LAB']:
                conn.execute(text(f"INSERT INTO {t_subjects} (subject_name) VALUES (:sub) ON CONFLICT DO NOTHING"), {"sub": sub})

# ==========================================
# AUTHENTICATION APIS
# ==========================================
@app.post("/api/login")
def login(username: str = Form(...), password: str = Form(...)):
    init_master_db()
    u = username.strip()
    with engine.begin() as conn:
        res = conn.execute(text("SELECT * FROM master_users WHERE username=:u AND password=:p"), {"u": u, "p": password}).fetchone()
    if res:
        init_tenant_db(u)
        return {"success": True, "user": u}
    raise HTTPException(status_code=400, detail="Invalid Faculty ID or Password.")

@app.post("/api/register")
def register(username: str = Form(...), password: str = Form(...)):
    init_master_db()
    u = username.strip()
    if not u or not password:
        raise HTTPException(status_code=400, detail="Both fields are required.")
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO master_users (username, password) VALUES (:u, :p)"), {"u": u, "p": password})
        init_tenant_db(u)
        return {"success": True, "message": "Portal registered successfully! You can now login."}
    except Exception:
        raise HTTPException(status_code=400, detail="Faculty ID already exists. Please choose another.")

@app.post("/api/student_login")
def student_login(reg_no: str = Form(...), name: str = Form(...)):
    init_master_db()
    r_no = reg_no.strip()
    s_name = name.strip()

    with engine.begin() as conn:
        faculties = conn.execute(text("SELECT username FROM master_users")).fetchall()
        for fac in faculties:
            f_id = fac[0]
            safe_uid = get_safe_prefix(f_id)
            t_students = f"{safe_uid}_students"
            try:
                conn.execute(text(f"SELECT 1 FROM {t_students} LIMIT 1"))
                st = conn.execute(text(f"SELECT id, name, roll_no FROM {t_students} WHERE LOWER(reg_no)=LOWER(:r) AND LOWER(name)=LOWER(:n)"), {"r": r_no, "n": s_name}).fetchone()
                if st:
                    init_tenant_db(f_id)
                    return {"success": True, "faculty_id": f_id, "reg_no": r_no, "name": st[1]}
            except Exception:
                continue

    raise HTTPException(status_code=400, detail="Student not found. Please verify your Registration Number and Name.")

@app.get("/api/student_dashboard_data/{faculty_id}/{reg_no}")
def get_student_dashboard_data(faculty_id: str, reg_no: str):
    init_tenant_db(faculty_id)
    safe_uid = get_safe_prefix(faculty_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"
    t_leaves = f"{safe_uid}_leaves"
    t_results = f"{safe_uid}_results"

    with engine.begin() as conn:
        st = conn.execute(text(f"SELECT id, name, roll_no FROM {t_students} WHERE LOWER(reg_no)=LOWER(:r)"), {"r": reg_no.strip()}).fetchone()
        if not st: 
            return {"error": "Student record not found in class"}
        st_id, st_name, st_roll = st[0], st[1], st[2]

        sub_rows = conn.execute(text(f"SELECT id, subject_name FROM {t_subjects} ORDER BY subject_name")).fetchall()
        sub_map = {r[1]: r[0] for r in sub_rows}

        sub_total_classes = {sub: conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid"), {"sid": sid}).fetchone()[0] or 0 for sub, sid in sub_map.items()}
        att_rows = conn.execute(text(f"SELECT subject_id, COUNT(*) FROM {t_attendance} WHERE student_id=:sid AND status='Present' GROUP BY subject_id"), {"sid": st_id}).fetchall()
        present_map = {r[0]: r[1] for r in att_rows}

        summary = []
        tot_p_all = 0
        tot_c_all = 0
        for sub, sid in sub_map.items():
            tot_c = sub_total_classes.get(sub, 0)
            tot_p = present_map.get(sid, 0)
            tot_p_all += tot_p
            tot_c_all += tot_c
            pct = round((tot_p / tot_c * 100)) if tot_c > 0 else 0
            summary.append({"subject": sub, "present": tot_p, "total": tot_c, "pct": pct})

        overall_pct = round((tot_p_all / tot_c_all * 100)) if tot_c_all > 0 else 0

        recent_records = conn.execute(text(f"""
            SELECT sub.subject_name, a.date, a.status 
            FROM {t_attendance} a 
            JOIN {t_subjects} sub ON a.subject_id = sub.id 
            WHERE a.student_id = :sid 
            ORDER BY a.date DESC
        """), {"sid": st_id}).fetchall()

        history = [{"subject": r[0], "date": r[1].split('#')[0], "status": r[2]} for r in recent_records]

        leaves = []
        try:
            leave_rows = conn.execute(text(f"""
                SELECT id, leave_type, COALESCE(subject, 'All Subjects'), from_date, to_date, reason, status, faculty_remark, created_at, document_data
                FROM {t_leaves}
                WHERE LOWER(reg_no) = LOWER(:r)
                ORDER BY id DESC
            """), {"r": reg_no.strip()}).fetchall()

            leaves = [{
                "id": r[0], "leave_type": r[1], "subject": r[2], "from_date": r[3],
                "to_date": r[4], "reason": r[5], "status": r[6], "faculty_remark": r[7] or '', "created_at": r[8] or '', "document_data": r[9] or ''
            } for r in leave_rows]
        except Exception:
            leaves = []

        results_data = []
        try:
            res_rows = conn.execute(text(f"SELECT result_type, file_data FROM {t_results} WHERE LOWER(reg_no) = LOWER(:r)"), {"r": reg_no.strip()}).fetchall()
            results_data = [{"type": r[0], "file_data": r[1]} for r in res_rows]
        except Exception:
            pass

        def get_cfg(k, def_v):
            try:
                res = conn.execute(text(f"SELECT value FROM {t_settings} WHERE key=:k"), {"k": k}).fetchone()
                return res[0] if res and res[0] else def_v
            except Exception:
                return def_v

        college_name = get_cfg('college_name', 'INTERNATIONAL SCHOOL OF MANAGEMENT (ISM)')
        subtitle = get_cfg('app_subtitle', 'ATTENDANCE MANAGEMENT SYSTEM')
        course = get_cfg('course_name', 'BCA')
        sec = get_cfg('section_name', 'Semester 1')
        college_logo = get_cfg('college_logo', 'https://i.ibb.co/3s68K1v/tree-logo.png')

        return {
            "student": {"name": st_name, "reg_no": reg_no, "roll_no": st_roll},
            "faculty_id": faculty_id,
            "overall_pct": overall_pct,
            "summary": summary,
            "history": history,
            "leaves": leaves,
            "results": results_data,
            "college_name": college_name,
            "course": f"{subtitle} | {course} | {sec}",
            "logo": college_logo
        }

# ==========================================
# RESULT UPLOAD API
# ==========================================
@app.post("/api/upload_result")
async def upload_result(
    faculty_id: str = Form(...),
    reg_no: str = Form(...),
    result_type: str = Form(...),
    file: UploadFile = File(...)
):
    try:
        encoded_doc = ""
        if file and file.filename:
            contents = await file.read()
            mime_type = file.content_type or "application/pdf"
            encoded_doc = f"data:{mime_type};base64,{base64.b64encode(contents).decode('utf-8')}"
        
        safe_uid = get_safe_prefix(faculty_id)
        t_results = f"{safe_uid}_results"
        
        with engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO {t_results} (reg_no, result_type, file_data)
                VALUES (:r, :rt, :fd)
                ON CONFLICT (reg_no, result_type)
                DO UPDATE SET file_data = EXCLUDED.file_data
            """), {"r": reg_no.strip(), "rt": result_type.strip(), "fd": encoded_doc})
        return {"success": True, "message": f"{result_type} uploaded successfully for {reg_no}!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Result Upload Failed: " + str(e))

@app.get("/api/faculty_results/{user_id}")
def get_faculty_results(user_id: str):
    safe_uid = get_safe_prefix(user_id)
    t_results = f"{safe_uid}_results"
    with engine.begin() as conn:
        try:
            rows = conn.execute(text(f"SELECT reg_no, result_type, file_data FROM {t_results}")).fetchall()
            res_map = {}
            for r, rt, fd in rows:
                if r not in res_map: res_map[r] = {}
                res_map[r][rt] = fd
            return {"results": res_map}
        except Exception:
            return {"results": {}}

# ==========================================
# LEAVE SYSTEM APIS
# ==========================================
@app.post("/api/apply_leave")
async def apply_leave(
    faculty_id: str = Form(...),
    reg_no: str = Form(...),
    student_name: str = Form(...),
    leave_type: str = Form(...),
    subject: str = Form(...),
    from_date: str = Form(...),
    to_date: str = Form(...),
    reason: str = Form(...),
    file: UploadFile = File(None)):
    try:
        encoded_doc = ""
        if file and file.filename:
            contents = await file.read()
            ext = file.filename.split('.')[-1].lower()
            mime_type = file.content_type or f"image/{ext}"
            encoded_doc = f"data:{mime_type};base64,{base64.b64encode(contents).decode('utf-8')}"

        init_tenant_db(faculty_id)
        safe_uid = get_safe_prefix(faculty_id)
        t_leaves = f"{safe_uid}_leaves"
        c_time = datetime.now().strftime("%Y-%m-%d %H:%M")
        with engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO {t_leaves} (reg_no, student_name, leave_type, subject, from_date, to_date, reason, status, created_at, document_data)
                VALUES (:r, :sn, :lt, :sub, :fd, :td, :re, 'Pending', :ca, :doc)
            """), {
                "r": reg_no.strip(),
                "sn": student_name.strip(),
                "lt": leave_type.strip(),
                "sub": subject.strip(),
                "fd": from_date.strip(),
                "td": to_date.strip(),
                "re": reason.strip(),
                "ca": c_time,
                "doc": encoded_doc
            })
        return {"success": True, "message": "Leave application sent to your faculty successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to apply leave: " + str(e))

@app.get("/api/leaves/{user_id}")
def get_faculty_leaves(user_id: str):
    init_tenant_db(user_id)
    safe_uid = get_safe_prefix(user_id)
    t_leaves = f"{safe_uid}_leaves"
    with engine.begin() as conn:
        rows = conn.execute(text(f"""
            SELECT id, reg_no, student_name, leave_type, COALESCE(subject, 'All Subjects'), from_date, to_date, reason, status, faculty_remark, created_at, document_data
            FROM {t_leaves}
            ORDER BY id DESC
        """)).fetchall()

        leaves = [{
            "id": r[0], "reg_no": r[1], "student_name": r[2], "leave_type": r[3],
            "subject": r[4], "from_date": r[5], "to_date": r[6], "reason": r[7],
            "status": r[8], "faculty_remark": r[9] or '', "created_at": r[10] or '', "document_data": r[11] or ''
        } for r in rows]
        return {"leaves": leaves}

@app.post("/api/update_leave_status")
def update_leave_status(
    user_id: str = Form(...),
    leave_id: int = Form(...),
    status: str = Form(...),
    faculty_remark: str = Form("")):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_leaves = f"{safe_uid}_leaves"
        with engine.begin() as conn:
            conn.execute(text(f"""
                UPDATE {t_leaves}
                SET status = :s, faculty_remark = :r
                WHERE id = :lid
            """), {"s": status, "r": faculty_remark.strip(), "lid": leave_id})
        return {"success": True, "message": f"Leave application marked as {status}!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

# ==========================================
# FACULTY CORE APIS
# ==========================================
@app.get("/api/data/{user_id}")
def get_dashboard_data(user_id: str, month: str = "July", year: int = 2026, subject: str = "BE", target_date: str = "2026-07-25"):
    init_tenant_db(user_id)
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"
    target_dt_pattern = f"{target_date}%"

    with engine.begin() as conn:
        total_students = conn.execute(text(f"SELECT COUNT(id) FROM {t_students}")).fetchone()[0] or 0
        sub_rows = conn.execute(text(f"SELECT subject_name FROM {t_subjects} ORDER BY subject_name")).fetchall()
        subjects = [r[0] for r in sub_rows]

        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None

        tc_count = 0
        present_today = 0
        if sub_id:
            tc_count = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            present_today = conn.execute(text(f"SELECT COUNT(date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :dt AND status='Present'"), {"sid": sub_id, "dt": target_dt_pattern}).fetchone()[0] or 0

        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)
        st_list = [{"id": s[0], "reg_no": s[1], "roll_no": s[2], "name": s[3]} for s in students]

        defaulters = []
        if sub_id and tc_count > 0:
            att_counts = conn.execute(text(f"""
                SELECT student_id, COUNT(*) FROM {t_attendance}
                WHERE subject_id = :sid AND date LIKE :d AND status = 'Present'
                GROUP BY student_id
            """), {"sid": sub_id, "d": date_pattern}).fetchall()
            pres_dict = {r[0]: r[1] for r in att_counts}

            for s in students:
                p_cnt = pres_dict.get(s[0], 0)
                pct = round((p_cnt / tc_count) * 100)
                if pct < 75:
                    defaulters.append({
                        "id": s[0],
                        "reg_no": s[1],
                        "roll_no": s[2],
                        "name": s[3],
                        "present": p_cnt,
                        "total": tc_count,
                        "pct": pct
                    })

        def get_cfg(k, def_v):
            res = conn.execute(text(f"SELECT value FROM {t_settings} WHERE key=:k"), {"k": k}).fetchone()
            return res[0] if res and res[0] else def_v

        c_name = get_cfg('college_name', 'INTERNATIONAL SCHOOL OF MANAGEMENT (ISM)')
        c_sub = get_cfg('app_subtitle', 'ATTENDANCE MANAGEMENT SYSTEM')
        c_course = get_cfg('course_name', 'BCA')
        c_sec = get_cfg('section_name', 'Semester 1')
        logo_url = get_cfg('college_logo', 'https://i.ibb.co/3s68K1v/tree-logo.png')

    return {
        "total_students": total_students,
        "subjects": subjects,
        "classes_conducted": tc_count,
        "present_today": present_today,
        "students": st_list,
        "defaulters": defaulters,
        "college_name": c_name,
        "app_subtitle": c_sub,
        "course_name": c_course,
        "section_name": c_sec,
        "college_logo": logo_url
    }

# ==========================================
# ABSENTEES LIST API & PDF GENERATOR
# ==========================================
@app.get("/api/absentees/{user_id}")
def get_absentees_list(user_id: str, subject: str = "BE", date_str: str = ""):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"

    with engine.begin() as conn:
        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        if not sub_id_res:
            return {"absentees": []}
        sub_id = sub_id_res[0]

        absentees_raw = conn.execute(text(f"""
            SELECT DISTINCT s.reg_no, s.roll_no, s.name
            FROM {t_students} s
            JOIN {t_attendance} a ON s.id = a.student_id
            WHERE a.subject_id = :sid AND a.date LIKE :dt AND a.status = 'Absent'
        """), {"sid": sub_id, "dt": f"{date_str}%"}).fetchall()

        absentees = [{"reg_no": r[0], "roll_no": r[1], "name": r[2]} for r in absentees_raw]
        
        def safe_roll(x):
            try:
                return int(''.join(filter(str.isdigit, str(x["roll_no"]))))
            except:
                return str(x["roll_no"])
        absentees = sorted(absentees, key=safe_roll)
        
        return {"absentees": absentees}

@app.get("/api/download_absentees_pdf/{user_id}")
def download_absentees_pdf(user_id: str, subject: str = "BE", date_str: str = ""):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import SimpleDocTemplate, Table as RLTable, TableStyle, Paragraph, Spacer
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    except ImportError:
        raise HTTPException(status_code=500, detail="ReportLab not installed")

    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"

    with engine.begin() as conn:
        c_name = conn.execute(text(f"SELECT value FROM {t_settings} WHERE key='college_name'")).fetchone()
        college_name = c_name[0] if c_name else "INTERNATIONAL SCHOOL OF MANAGEMENT (ISM)"

        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None

        absentees = []
        if sub_id and date_str:
            absentees_raw = conn.execute(text(f"""
                SELECT DISTINCT s.roll_no, s.reg_no, s.name
                FROM {t_students} s
                JOIN {t_attendance} a ON s.id = a.student_id
                WHERE a.subject_id = :sid AND a.date LIKE :dt AND a.status = 'Absent'
            """), {"sid": sub_id, "dt": f"{date_str}%"}).fetchall()
            
            def safe_roll(x):
                try:
                    return int(''.join(filter(str.isdigit, str(x[0]))))
                except:
                    return str(x[0])
            absentees = sorted(absentees_raw, key=safe_roll)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('HeaderTitle', parent=styles['Heading1'], fontName='Helvetica-Bold', fontSize=14, textColor=colors.HexColor('#0f172a'), alignment=1)
    sub_style = ParagraphStyle('HeaderSub', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, textColor=colors.HexColor('#dc2626'), alignment=1)
    cell_name_style = ParagraphStyle('CellName', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, leading=12, textColor=colors.HexColor('#0f172a'))
    cell_center_style = ParagraphStyle('CellCenter', parent=styles['Normal'], fontName='Helvetica', fontSize=10, alignment=1)

    headers = ["Sl No", "Roll No", "Reg No", "Student Name"]
    table_data = [[
        Paragraph(f"<b>{h}</b>", ParagraphStyle('Hdr', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, textColor=colors.whitesmoke, alignment=1)) for h in headers
    ]]

    for idx, d in enumerate(absentees, start=1):
        table_data.append([
            Paragraph(str(idx), cell_center_style),
            Paragraph(str(d[0]), cell_center_style),
            Paragraph(str(d[1]), cell_center_style),
            Paragraph(str(d[2]), cell_name_style)
        ])

    pdf_buf = io.BytesIO()
    doc = SimpleDocTemplate(pdf_buf, pagesize=A4, rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
    elements = [
        Paragraph(college_name, title_style),
        Paragraph(f"DAILY ABSENTEES REPORT — {subject} ({date_str})", sub_style),
        Spacer(1, 15)
    ]

    col_widths = [50, 80, 100, 270]

    t = RLTable(table_data, colWidths=col_widths, repeatRows=1)
    
    if not absentees:
        table_data.append([Paragraph("No Absentees / Data Not Found for this date", cell_center_style), "", "", ""])
        style = TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#991b1b')),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#fca5a5')),
            ('SPAN', (0, 1), (3, 1))
        ])
    else:
        style = TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#991b1b')),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#fca5a5')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#fef2f2')])
        ])
        
    t.setStyle(style)
    elements.append(t)
    doc.build(elements)
    pdf_buf.seek(0)
    return StreamingResponse(pdf_buf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=Absentees_{subject}_{date_str}.pdf"})

@app.get("/api/download_defaulters_excel/{user_id}")
def download_defaulters_excel(user_id: str, month: str = "July", year: int = 2026, subject: str = "BE"):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"

    with engine.begin() as conn:
        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None
        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)

        defaulters_data = []
        if sub_id:
            tc_count = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            if tc_count > 0:
                att_counts = conn.execute(text(f"""
                    SELECT student_id, COUNT(*) FROM {t_attendance}
                    WHERE subject_id = :sid AND date LIKE :d AND status = 'Present'
                    GROUP BY student_id
                """), {"sid": sub_id, "d": date_pattern}).fetchall()
                pres_dict = {r[0]: r[1] for r in att_counts}

                for s in students:
                    p_cnt = pres_dict.get(s[0], 0)
                    pct = round((p_cnt / tc_count) * 100)
                    if pct < 75:
                        defaulters_data.append({
                            "Registration No": s[1],
                            "Roll No": s[2],
                            "Student Name": s[3],
                            "Subject": subject,
                            "Present Classes": p_cnt,
                            "Total Classes": tc_count,
                            "Attendance %": f"{pct}%",
                            "Status": "Defaulter (< 75%)"
                        })

    df = pd.DataFrame(defaulters_data)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name="Defaulters")
    output.seek(0)
    return StreamingResponse(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename=Defaulters_{subject}_{month}_{year}.xlsx"})

@app.get("/api/download_defaulters_pdf/{user_id}")
def download_defaulters_pdf(user_id: str, month: str = "July", year: int = 2026, subject: str = "BE"):
    try:
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.platypus import SimpleDocTemplate, Table as RLTable, TableStyle, Paragraph, Spacer
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    except ImportError:
        raise HTTPException(status_code=500, detail="ReportLab not installed")

    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"

    with engine.begin() as conn:
        c_name = conn.execute(text(f"SELECT value FROM {t_settings} WHERE key='college_name'")).fetchone()
        college_name = c_name[0] if c_name else "INTERNATIONAL SCHOOL OF MANAGEMENT (ISM)"

        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None
        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)

        defaulters = []
        if sub_id:
            tc_count = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            if tc_count > 0:
                att_counts = conn.execute(text(f"""
                    SELECT student_id, COUNT(*) FROM {t_attendance}
                    WHERE subject_id = :sid AND date LIKE :d AND status = 'Present'
                    GROUP BY student_id
                """), {"sid": sub_id, "d": date_pattern}).fetchall()
                pres_dict = {r[0]: r[1] for r in att_counts}

                for s in students:
                    p_cnt = pres_dict.get(s[0], 0)
                    pct = round((p_cnt / tc_count) * 100)
                    if pct < 75:
                        defaulters.append((s[2], s[1], s[3], f"{p_cnt} / {tc_count}", f"{pct}%"))

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('HeaderTitle', parent=styles['Heading1'], fontName='Helvetica-Bold', fontSize=14, textColor=colors.HexColor('#0f172a'), alignment=1)
    sub_style = ParagraphStyle('HeaderSub', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, textColor=colors.HexColor('#dc2626'), alignment=1)
    cell_name_style = ParagraphStyle('CellName', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, leading=11, textColor=colors.HexColor('#0f172a'))
    cell_center_style = ParagraphStyle('CellCenter', parent=styles['Normal'], fontName='Helvetica', fontSize=9, alignment=1)

    headers = ["Roll No", "Reg No", "Student Name", "Present / Total", "Attendance %", "Status"]
    table_data = [[
        Paragraph(f"<b>{h}</b>", ParagraphStyle('Hdr', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, textColor=colors.whitesmoke, alignment=1)) for h in headers
    ]]

    for d in defaulters:
        table_data.append([
            Paragraph(str(d[0]), cell_center_style),
            Paragraph(str(d[1]), cell_center_style),
            Paragraph(str(d[2]), cell_name_style),
            Paragraph(str(d[3]), cell_center_style),
            Paragraph(f"<font color='#dc2626'><b>{d[4]}</b></font>", cell_center_style),
            Paragraph("<font color='#dc2626'><b>Shortage (<75%)</b></font>", cell_center_style)
        ])

    pdf_buf = io.BytesIO()
    doc = SimpleDocTemplate(pdf_buf, pagesize=landscape(A4), rightMargin=20, leftMargin=20, topMargin=20, bottomMargin=20)
    elements = [
        Paragraph(college_name, title_style),
        Paragraph(f"ATTENDANCE DEFAULTERS LIST (< 75%) — {subject} ({month.upper()} {year})", sub_style),
        Spacer(1, 12)
    ]

    col_widths = [60, 90, 310, 110, 100, 130] 

    t = RLTable(table_data, colWidths=col_widths, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#991b1b')),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#fca5a5')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#fef2f2')])
    ]))
    elements.append(t)
    doc.build(elements)
    pdf_buf.seek(0)
    return StreamingResponse(pdf_buf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=Defaulters_{subject}_{month}_{year}.pdf"})

@app.get("/api/attendance_table/{user_id}")
def get_attendance_table(user_id: str, month: str = "July", year: int = 2026, subject: str = "BE"):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"
    num_days = calendar.monthrange(year, month_num)[1]

    with engine.begin() as conn:
        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None

        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)

        att_map = {}
        tc_count = 0
        if sub_id:
            tc_count = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            records = conn.execute(text(f"""
                SELECT s.reg_no, a.date, a.status FROM {t_attendance} a 
                JOIN {t_students} s ON a.student_id = s.id
                WHERE a.subject_id = :sid AND a.date LIKE :d
            """), {"sid": sub_id, "d": date_pattern}).fetchall()

            for r_no, d_str, stat in records:
                try:
                    day_idx = int(d_str.split('-')[2].split('#')[0])
                    if r_no not in att_map: att_map[r_no] = {}
                    if day_idx not in att_map[r_no]: att_map[r_no][day_idx] = []
                    att_map[r_no][day_idx].append('P' if stat == 'Present' else 'A')
                except Exception:
                    pass

        result = []
        for s in students:
            s_id, reg, roll, name = s
            days_data = {}
            total_p = 0
            for d in range(1, num_days + 1):
                vals = att_map.get(reg, {}).get(d, [])
                if not vals:
                    val = ""
                elif len(vals) == 1:
                    val = vals[0]
                else:
                    p_c = vals.count('P')
                    a_c = vals.count('A')
                    if p_c > 0 and a_c == 0:
                        val = f"P{p_c}x"
                    elif a_c > 0 and p_c == 0:
                        val = f"A{a_c}x"
                    else:
                        val = f"P{p_c}A{a_c}"
                        
                days_data[d] = val
                total_p += vals.count('P')
                
            pct = round((total_p / tc_count * 100)) if tc_count > 0 else 0
            result.append({"id": s_id, "reg_no": reg, "roll_no": roll, "name": name, "days": days_data, "pct": pct})

    return {"num_days": num_days, "table_data": result, "total_classes": tc_count}

@app.get("/api/download_table_excel/{user_id}")
def download_table_excel(user_id: str, month: str = "July", year: int = 2026, subject: str = "BE"):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"
    num_days = calendar.monthrange(year, month_num)[1]

    with engine.begin() as conn:
        sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
        sub_id = sub_id_res[0] if sub_id_res else None

        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)

        att_map = {}
        tc_count = 0
        if sub_id:
            tc_count = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            records = conn.execute(text(f"""
                SELECT s.reg_no, a.date, a.status FROM {t_attendance} a 
                JOIN {t_students} s ON a.student_id = s.id
                WHERE a.subject_id = :sid AND a.date LIKE :d
            """), {"sid": sub_id, "d": date_pattern}).fetchall()

            for r_no, d_str, stat in records:
                try:
                    day_idx = int(d_str.split('-')[2].split('#')[0])
                    if r_no not in att_map: att_map[r_no] = {}
                    if day_idx not in att_map[r_no]: att_map[r_no][day_idx] = []
                    att_map[r_no][day_idx].append('P' if stat == 'Present' else 'A')
                except Exception:
                    pass

        data = []
        for s in students:
            s_id, reg, roll, name = s
            row = {"Registration No": reg, "Roll No": roll, "Student Name": name}
            total_p = 0
            for d in range(1, num_days + 1):
                vals = att_map.get(reg, {}).get(d, [])
                if not vals:
                    val = ""
                elif len(vals) == 1:
                    val = vals[0]
                else:
                    p_c = vals.count('P')
                    a_c = vals.count('A')
                    if p_c > 0 and a_c == 0:
                        val = f"P{p_c}x"
                    elif a_c > 0 and p_c == 0:
                        val = f"A{a_c}x"
                    else:
                        val = f"P{p_c}A{a_c}"
                        
                row[str(d)] = val
                total_p += vals.count('P')
                
            pct = round((total_p / tc_count * 100)) if tc_count > 0 else 0
            row["Overall %"] = f"{pct}%"
            data.append(row)

    df = pd.DataFrame(data)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name=f"{subject}_{month}")
    output.seek(0)
    return StreamingResponse(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename=Daily_Table_{subject}_{month}_{year}.xlsx"})

@app.get("/api/compile_report/{user_id}")
def get_compile_report(user_id: str, month: str = "July", year: int = 2026):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"

    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"

    with engine.begin() as conn:
        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)
        sub_rows = conn.execute(text(f"SELECT id, subject_name FROM {t_subjects} ORDER BY subject_name")).fetchall()

        sub_map = {s[1]: s[0] for s in sub_rows}
        subjects = list(sub_map.keys())

        sub_total_classes = {}
        for sub, sub_id in sub_map.items():
            cnt = conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sub_id, "d": date_pattern}).fetchone()[0] or 0
            sub_total_classes[sub] = cnt

        att_rows = conn.execute(text(f"""
            SELECT student_id, subject_id, COUNT(*) FROM {t_attendance} 
            WHERE status='Present' AND date LIKE :d 
            GROUP BY student_id, subject_id
        """), {"d": date_pattern}).fetchall()

        present_map = {(r[0], r[1]): r[2] for r in att_rows}

        report = []
        for st in students:
            st_id, reg, roll, name = st
            row = {"reg_no": reg, "roll_no": roll, "name": name, "subs": {}}
            tot_p_all = 0
            tot_c_all = 0
            for sub, sub_id in sub_map.items():
                tot_c = sub_total_classes.get(sub, 0)
                tot_p = present_map.get((st_id, sub_id), 0)
                tot_p_all += tot_p
                tot_c_all += tot_c
                pct = round((tot_p / tot_c * 100)) if tot_c > 0 else 0
                row["subs"][sub] = f"{tot_p}/{tot_c} ({pct}%)"

            overall_pct = round((tot_p_all / tot_c_all * 100), 1) if tot_c_all > 0 else 0
            row["overall"] = f"{overall_pct}%"
            report.append(row)

    return {"subjects": subjects, "report": report}

@app.get("/api/download_excel/{user_id}")
def download_excel(user_id: str, month: str = "July", year: int = 2026):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"

    with engine.begin() as conn:
        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)
        sub_rows = conn.execute(text(f"SELECT id, subject_name FROM {t_subjects} ORDER BY subject_name")).fetchall()
        sub_map = {s[1]: s[0] for s in sub_rows}

        sub_total_classes = {sub: conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sid, "d": date_pattern}).fetchone()[0] or 0 for sub, sid in sub_map.items()}
        att_rows = conn.execute(text(f"SELECT student_id, subject_id, COUNT(*) FROM {t_attendance} WHERE status='Present' AND date LIKE :d GROUP BY student_id, subject_id"), {"d": date_pattern}).fetchall()
        present_map = {(r[0], r[1]): r[2] for r in att_rows}

        data = []
        for st in students:
            st_id, reg, roll, name = st
            row = {"Registration No": reg, "Roll No": roll, "Student Name": name}
            tot_p_all, tot_c_all = 0, 0
            for sub, sub_id in sub_map.items():
                tot_c = sub_total_classes.get(sub, 0)
                tot_p = present_map.get((st_id, sub_id), 0)
                tot_p_all += tot_p
                tot_c_all += tot_c
                pct = round((tot_p / tot_c * 100)) if tot_c > 0 else 0
                row[f"{sub} (P/T)"] = f"{tot_p}/{tot_c}"
                row[f"{sub} (%)"] = f"{pct}%"
            overall_pct = round((tot_p_all / tot_c_all * 100), 1) if tot_c_all > 0 else 0
            row["Overall %"] = f"{overall_pct}%"
            data.append(row)

    df = pd.DataFrame(data)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name=f"{month}_{year}")
    output.seek(0)
    return StreamingResponse(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename=Attendance_Report_{month}_{year}.xlsx"})

@app.get("/api/download_pdf/{user_id}")
def download_pdf(user_id: str, month: str = "July", year: int = 2026):
    try:
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.platypus import SimpleDocTemplate, Table as RLTable, TableStyle, Paragraph, Spacer
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    except ImportError:
        raise HTTPException(status_code=500, detail="ReportLab not installed")

    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    t_settings = f"{safe_uid}_settings"
    month_num = list(calendar.month_name).index(month) if month in list(calendar.month_name) else 7
    date_pattern = f"{year}-{month_num:02d}-%"

    with engine.begin() as conn:
        students_raw = conn.execute(text(f"SELECT id, reg_no, roll_no, name FROM {t_students}")).fetchall()
        students = sort_students_safely(students_raw)
        sub_rows = conn.execute(text(f"SELECT id, subject_name FROM {t_subjects} ORDER BY subject_name")).fetchall()
        sub_map = {s[1]: s[0] for s in sub_rows}
        subjects = list(sub_map.keys())

        sub_total_classes = {sub: conn.execute(text(f"SELECT COUNT(DISTINCT date) FROM {t_attendance} WHERE subject_id=:sid AND date LIKE :d"), {"sid": sid, "d": date_pattern}).fetchone()[0] or 0 for sub, sid in sub_map.items()}
        att_rows = conn.execute(text(f"SELECT student_id, subject_id, COUNT(*) FROM {t_attendance} WHERE status='Present' AND date LIKE :d GROUP BY student_id, subject_id"), {"d": date_pattern}).fetchall()
        present_map = {(r[0], r[1]): r[2] for r in att_rows}

        c_name = conn.execute(text(f"SELECT value FROM {t_settings} WHERE key='college_name'")).fetchone()
        college_name = c_name[0] if c_name else "INTERNATIONAL SCHOOL OF MANAGEMENT (ISM)"

        styles = getSampleStyleSheet()
        title_style = ParagraphStyle('HeaderTitle', parent=styles['Heading1'], fontName='Helvetica-Bold', fontSize=14, textColor=colors.HexColor('#0f172a'), alignment=1)
        sub_style = ParagraphStyle('HeaderSub', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, textColor=colors.HexColor('#d97706'), alignment=1)
        cell_name_style = ParagraphStyle('CellName', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=colors.HexColor('#0f172a'))
        cell_center_style = ParagraphStyle('CellCenter', parent=styles['Normal'], fontName='Helvetica', fontSize=8, leading=10, alignment=1)
        hdr_style = ParagraphStyle('Hdr', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=colors.whitesmoke, alignment=1)

        headers = ["Roll", "Reg No", "Student Name"] + subjects + ["Overall %"]
        table_data = [[Paragraph(f"<b>{h}</b>", hdr_style) for h in headers]]

        for st in students:
            st_id, reg, roll, name = st
            row = [
                Paragraph(str(roll), cell_center_style),
                Paragraph(str(reg), cell_center_style),
                Paragraph(str(name), cell_name_style)
            ]
            tot_p_all, tot_c_all = 0, 0
            for sub, sub_id in sub_map.items():
                tot_c = sub_total_classes.get(sub, 0)
                tot_p = present_map.get((st_id, sub_id), 0)
                tot_p_all += tot_p
                tot_c_all += tot_c
                pct = round((tot_p / tot_c * 100)) if tot_c > 0 else 0
                row.append(Paragraph(f"{tot_p}/{tot_c}<br/>({pct}%)", cell_center_style))
            overall_pct = round((tot_p_all / tot_c_all * 100), 1) if tot_c_all > 0 else 0
            row.append(Paragraph(f"<b>{overall_pct}%</b>", cell_center_style))
            table_data.append(row)

    total_table_width = 800
    num_subs = len(subjects)
    fixed_roll_w = 40
    fixed_reg_w = 80
    fixed_pct_w = 55
    sub_col_w = max(48, min(70, int(380 / max(1, num_subs))))
    name_col_w = max(180, total_table_width - (fixed_roll_w + fixed_reg_w + fixed_pct_w + (sub_col_w * num_subs)))

    col_widths = [fixed_roll_w, fixed_reg_w, name_col_w] + [sub_col_w] * num_subs + [fixed_pct_w]

    pdf_buf = io.BytesIO()
    doc = SimpleDocTemplate(pdf_buf, pagesize=landscape(A4), rightMargin=15, leftMargin=15, topMargin=15, bottomMargin=15)
    elements = [
        Paragraph(college_name, title_style),
        Paragraph(f"CONSOLIDATED ATTENDANCE REPORT — {month.upper()} {year}", sub_style),
        Spacer(1, 10)
    ]

    t = RLTable(table_data, colWidths=col_widths, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e3a8a')),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f0f9ff')])
    ]))
    elements.append(t)
    doc.build(elements)
    pdf_buf.seek(0)
    return StreamingResponse(pdf_buf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=Attendance_Report_{month}_{year}.pdf"})

@app.post("/api/mark_attendance")
def mark_attendance(
    user_id: str = Form(...), 
    student_id: int = Form(...), 
    subject: str = Form(...), 
    date_str: str = Form(...), 
    status: str = Form(...),
    multiplier: int = Form(1)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_subjects = f"{safe_uid}_subjects"
        t_attendance = f"{safe_uid}_attendance"

        with engine.begin() as conn:
            sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
            if not sub_id_res: raise HTTPException(status_code=400, detail="Subject not found.")
            sub_id = sub_id_res[0]

            dt_pattern = f"{date_str}%"
            conn.execute(text(f"DELETE FROM {t_attendance} WHERE student_id=:sid AND subject_id=:subid AND date LIKE :dt"), 
                         {"sid": student_id, "subid": sub_id, "dt": dt_pattern})

            if status != 'Clear':
                for i in range(multiplier):
                    dt_insert = date_str if multiplier == 1 else f"{date_str}#{i+1}"
                    conn.execute(text(f"""
                        INSERT INTO {t_attendance} (student_id, subject_id, date, status) 
                        VALUES (:sid, :subid, :dt, :stat) 
                    """), {"sid": student_id, "subid": sub_id, "dt": dt_insert, "stat": status})
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/reset_attendance")
def reset_attendance(user_id: str = Form(...), scope: str = Form(...), reg_no: str = Form(None), subject: str = Form("All Subjects"), date_str: str = Form(None)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_students = f"{safe_uid}_students"
        t_subjects = f"{safe_uid}_subjects"
        t_attendance = f"{safe_uid}_attendance"

        with engine.begin() as conn:
            if scope == "single" and reg_no:
                s_res = conn.execute(text(f"SELECT id FROM {t_students} WHERE reg_no=:r"), {"r": reg_no}).fetchone()
                if s_res:
                    s_id = s_res[0]
                    if subject == "All Subjects":
                        conn.execute(text(f"DELETE FROM {t_attendance} WHERE student_id=:sid"), {"sid": s_id})
                    else:
                        sub_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
                        if sub_res:
                            conn.execute(text(f"DELETE FROM {t_attendance} WHERE student_id=:sid AND subject_id=:subid"), {"sid": s_id, "subid": sub_res[0]})
            elif scope == "class":
                if subject == "All Subjects":
                    conn.execute(text(f"DELETE FROM {t_attendance}"))
                else:
                    sub_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
                    if sub_res:
                        conn.execute(text(f"DELETE FROM {t_attendance} WHERE subject_id=:subid"), {"subid": sub_res[0]})
            elif scope == "date" and date_str:
                dt_pattern = f"{date_str}%"
                if subject == "All Subjects":
                    conn.execute(text(f"DELETE FROM {t_attendance} WHERE date LIKE :dt"), {"dt": dt_pattern})
                else:
                    sub_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
                    if sub_res:
                        conn.execute(text(f"DELETE FROM {t_attendance} WHERE date LIKE :dt AND subject_id=:subid"), {"dt": dt_pattern, "subid": sub_res[0]})
        return {"success": True, "message": "Attendance logs reset executed successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/delete_all_students")
def delete_all_students(user_id: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        with engine.begin() as conn:
            conn.execute(text(f"DELETE FROM {safe_uid}_attendance"))
            conn.execute(text(f"DELETE FROM {safe_uid}_student_details"))
            conn.execute(text(f"DELETE FROM {safe_uid}_leaves"))
            conn.execute(text(f"DELETE FROM {safe_uid}_results"))
            conn.execute(text(f"DELETE FROM {safe_uid}_students"))
        return {"success": True, "message": "All students and their records deleted successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.get("/api/student_details/{user_id}/{reg_no}")
def get_student_profile(user_id: str, reg_no: str):
    safe_uid = get_safe_prefix(user_id)
    t_details = f"{safe_uid}_student_details"

    with engine.begin() as conn:
        res = conn.execute(text(f"SELECT email, contact, parent_name, parent_contact, res_type, photo_data FROM {t_details} WHERE reg_no=:r"), {"r": reg_no}).fetchone()

    if res:
        return {
            "email": res[0] or f"student@{reg_no.lower()}.ism.ac.in",
            "contact": res[1] or "+91 85000 00000",
            "parent_name": res[2] or "Parent / Guardian",
            "parent_contact": res[3] or "+91 98000 00000",
            "res_type": res[4] or "🏠 HOSTELER (Hostel Resident)",
            "photo_data": res[5] or "https://cdn-icons-png.flaticon.com/512/3135/3135715.png"
        }
    return {
        "email": f"student@{reg_no.lower()}.ism.ac.in",
        "contact": "+91 85000 00000",
        "parent_name": "Parent / Guardian",
        "parent_contact": "+91 98000 00000",
        "res_type": "🏠 HOSTELER (Hostel Resident)",
        "photo_data": "https://cdn-icons-png.flaticon.com/512/3135/3135715.png"
    }

@app.post("/api/add_student")
def add_student(user_id: str = Form(...), reg_no: str = Form(...), roll_no: str = Form(...), name: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_students = f"{safe_uid}_students"
        reg_clean = reg_no.strip()

        with engine.begin() as conn:
            faculties = conn.execute(text("SELECT username FROM master_users")).fetchall()
            for fac in faculties:
                f_id = fac[0]
                if f_id == user_id:
                    continue
                other_t = f"{get_safe_prefix(f_id)}_students"
                try:
                    exists = conn.execute(text(f"SELECT 1 FROM {other_t} WHERE LOWER(reg_no)=LOWER(:r)"), {"r": reg_clean}).fetchone()
                    if exists:
                        raise HTTPException(status_code=400, detail="This Registration Number is already registered in another class.")
                except HTTPException:
                    raise
                except Exception:
                    pass

            conn.execute(text(f"INSERT INTO {t_students} (reg_no, roll_no, name) VALUES (:r, :ro, :n) ON CONFLICT (reg_no) DO NOTHING"), {"r": reg_clean, "ro": roll_no.strip(), "n": name.strip()})
        return {"success": True, "message": "Student added successfully!"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/delete_student")
def delete_student(user_id: str = Form(...), reg_no: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        r = reg_no.strip()
        with engine.begin() as conn:
            s_res = conn.execute(text(f"SELECT id FROM {safe_uid}_students WHERE reg_no=:r"), {"r": r}).fetchone()
            if s_res:
                conn.execute(text(f"DELETE FROM {safe_uid}_attendance WHERE student_id=:sid"), {"sid": s_res[0]})
            
            conn.execute(text(f"DELETE FROM {safe_uid}_student_details WHERE reg_no=:r"), {"r": r})
            conn.execute(text(f"DELETE FROM {safe_uid}_leaves WHERE reg_no=:r"), {"r": r})
            conn.execute(text(f"DELETE FROM {safe_uid}_results WHERE reg_no=:r"), {"r": r})
            conn.execute(text(f"DELETE FROM {safe_uid}_students WHERE reg_no=:r"), {"r": r})
            
        return {"success": True, "message": "Single student deleted successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/import_students")
async def import_students(user_id: str = Form(...), file: UploadFile = File(...)):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    contents = await file.read()

    try:
        if file.filename.endswith('.csv'): 
            df_raw = pd.read_csv(io.BytesIO(contents))
        else: 
            df_raw = pd.read_excel(io.BytesIO(contents))

        def clean_col(c):
            return re.sub(r'[^a-zA-Z0-9]', '', str(c).lower())

        cleaned_cols = {col: clean_col(col) for col in df_raw.columns}
        cols = list(df_raw.columns)

        mapped_reg, mapped_roll, mapped_name = None, None, None

        for orig_col, clean_name in cleaned_cols.items():
            if not mapped_reg and ('reg' in clean_name or 'enrol' in clean_name or 'id' in clean_name):
                mapped_reg = orig_col
            elif not mapped_roll and ('roll' in clean_name or 'sl' in clean_name or 'sr' in clean_name or 'sn' in clean_name or 'serial' in clean_name):
                mapped_roll = orig_col
            elif not mapped_name and ('name' in clean_name or 'student' in clean_name):
                mapped_name = orig_col

        if not mapped_reg and len(cols) > 0: mapped_reg = cols[0]
        if not mapped_roll and len(cols) > 1: mapped_roll = cols[1]
        if not mapped_name and len(cols) > 2: mapped_name = cols[2]

        if not mapped_reg or not mapped_name:
            raise HTTPException(status_code=400, detail="Error: Could not find Reg No and Name columns in file.")

        inserted_students = 0
        skipped_list = []

        with engine.begin() as conn:
            other_regs = set()
            faculties = conn.execute(text("SELECT username FROM master_users")).fetchall()
            for fac in faculties:
                f_id = fac[0]
                if f_id == user_id:
                    continue
                other_t = f"{get_safe_prefix(f_id)}_students"
                try:
                    res = conn.execute(text(f"SELECT reg_no FROM {other_t}")).fetchall()
                    for r in res:
                        other_regs.add(str(r[0]).strip().lower())
                except Exception:
                    pass

            for _, row in df_raw.iterrows():
                reg = str(row.get(mapped_reg, "")).strip()
                if reg.endswith('.0'): reg = reg[:-2]
                if reg.lower() == 'nan': reg = ""

                roll = str(row.get(mapped_roll, "")) if mapped_roll else ""
                roll = roll.strip()
                if roll.endswith('.0'): roll = roll[:-2]
                if roll.lower() == 'nan': roll = ""

                name = str(row.get(mapped_name, "")).strip()
                if name.lower() == 'nan': name = ""

                if reg and name:
                    if reg.lower() in other_regs:
                        skipped_list.append(f"{reg} - {name}")
                        continue

                    conn.execute(text(f"""
                        INSERT INTO {t_students} (reg_no, roll_no, name) 
                        VALUES (:r, :ro, :n) 
                        ON CONFLICT (reg_no) 
                        DO UPDATE SET roll_no = EXCLUDED.roll_no, name = EXCLUDED.name
                    """), {"r": reg, "ro": roll, "n": name})
                    inserted_students += 1

        return {"success": True, "message": f"Successfully registered {inserted_students} students.", "skipped": skipped_list}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail="Import Failed: " + str(e))

@app.post("/api/import_attendance")
async def import_attendance(user_id: str = Form(...), file: UploadFile = File(...), subject: str = Form(...), date_str: str = Form(...)):
    safe_uid = get_safe_prefix(user_id)
    t_students = f"{safe_uid}_students"
    t_subjects = f"{safe_uid}_subjects"
    t_attendance = f"{safe_uid}_attendance"
    contents = await file.read()

    try:
        if file.filename.endswith('.csv'): 
            df_raw = pd.read_csv(io.BytesIO(contents))
        else: 
            df_raw = pd.read_excel(io.BytesIO(contents))

        def clean_col(c):
            return re.sub(r'[^a-zA-Z0-9]', '', str(c).lower())

        cleaned_cols = {col: clean_col(col) for col in df_raw.columns}
        cols = list(df_raw.columns)

        mapped_reg, mapped_name, mapped_att = None, None, None

        for orig_col, clean_name in cleaned_cols.items():
            if not mapped_reg and ('reg' in clean_name or 'enrol' in clean_name or 'id' in clean_name):
                mapped_reg = orig_col
            elif not mapped_name and ('name' in clean_name or 'student' in clean_name):
                mapped_name = orig_col

        try:
            target_day = str(int(date_str.split('-')[2].split('#')[0]))
            if target_day in cols:
                mapped_att = target_day
            elif int(target_day) in cols:
                mapped_att = int(target_day)
        except Exception:
            pass

        if not mapped_att:
            for orig_col, clean_name in cleaned_cols.items():
                if ('att' in clean_name or 'stat' in clean_name or 'pa' in clean_name or 'mark' in clean_name or 'present' in clean_name):
                    mapped_att = orig_col
                    break

        if not mapped_reg and len(cols) > 0: mapped_reg = cols[0]

        if not mapped_att and len(cols) > 1: 
            if cols[-1] == 'Overall %' and len(cols) > 2:
                mapped_att = cols[-2]
            else:
                mapped_att = cols[-1]

        if not mapped_reg or not mapped_att:
            raise HTTPException(status_code=400, detail="Error: File must contain Reg No and Attendance Status columns.")

        inserted_att = 0
        with engine.begin() as conn:
            sub_id_res = conn.execute(text(f"SELECT id FROM {t_subjects} WHERE subject_name=:s"), {"s": subject}).fetchone()
            if not sub_id_res:
                 raise HTTPException(status_code=400, detail="Error: Selected Subject not found in database.")
            sub_id = sub_id_res[0]

            for _, row in df_raw.iterrows():
                reg = str(row.get(mapped_reg, "")).strip()
                if reg.endswith('.0'): reg = reg[:-2]
                if reg.lower() == 'nan': reg = ""

                if reg:
                    att_val = str(row.get(mapped_att, "")).strip().lower()
                    status = ""
                    if att_val in ['p', 'present', '1', 'yes', 'true', 'y']:
                        status = 'Present'
                    elif att_val in ['a', 'absent', '0', 'no', 'false', 'n']:
                        status = 'Absent'

                    if status:
                        s_res = conn.execute(text(f"SELECT id FROM {t_students} WHERE reg_no=:r"), {"r": reg}).fetchone()
                        if s_res:
                            student_id = s_res[0]
                            conn.execute(text(f"""
                                INSERT INTO {t_attendance} (student_id, subject_id, date, status) 
                                VALUES (:sid, :subid, :dt, :stat) 
                                ON CONFLICT (student_id, subject_id, date) 
                                DO UPDATE SET status = :stat
                            """), {"sid": student_id, "subid": sub_id, "dt": date_str, "stat": status})
                            inserted_att += 1

        return {"success": True, "message": f"Successfully marked attendance for {inserted_att} students on {date_str} for subject {subject}."}

    except Exception as e:
        raise HTTPException(status_code=400, detail="Attendance Import Failed: " + str(e))

@app.post("/api/add_subject")
def add_subject(user_id: str = Form(...), subject_name: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_subjects = f"{safe_uid}_subjects"
        with engine.begin() as conn:
            conn.execute(text(f"INSERT INTO {t_subjects} (subject_name) VALUES (:s) ON CONFLICT DO NOTHING"), {"s": subject_name.strip()})
        return {"success": True, "message": "Subject added successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/delete_subject")
def delete_subject(user_id: str = Form(...), subject_name: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_subjects = f"{safe_uid}_subjects"
        with engine.begin() as conn:
            conn.execute(text(f"DELETE FROM {t_subjects} WHERE subject_name=:s"), {"s": subject_name.strip()})
        return {"success": True, "message": "Subject deleted successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/upload_logo")
async def upload_logo(user_id: str = Form(...), file: UploadFile = File(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_settings = f"{safe_uid}_settings"
        contents = await file.read()
        ext = file.filename.split('.')[-1].lower()
        b64_val = f"data:image/{ext};base64,{base64.b64encode(contents).decode('utf-8')}"
        with engine.begin() as conn:
            conn.execute(text(f"INSERT INTO {t_settings} (key, value) VALUES ('college_logo', :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"v": b64_val})
        return {"success": True, "logo_url": b64_val, "message": "College logo updated and stored securely!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/save_college_profile")
def save_college_profile(user_id: str = Form(...), college_name: str = Form(...), subtitle: str = Form(...), course_name: str = Form(...), section_name: str = Form(...)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_settings = f"{safe_uid}_settings"
        with engine.begin() as conn:
            conn.execute(text(f"INSERT INTO {t_settings} (key, value) VALUES ('college_name', :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"v": college_name})
            conn.execute(text(f"INSERT INTO {t_settings} (key, value) VALUES ('app_subtitle', :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"v": subtitle})
            conn.execute(text(f"INSERT INTO {t_settings} (key, value) VALUES ('course_name', :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"v": course_name})
            conn.execute(text(f"INSERT INTO {t_settings} (key, value) VALUES ('section_name', :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"v": section_name})
        return {"success": True, "message": "College profile updated successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.post("/api/save_student_profile")
async def save_student_profile(user_id: str = Form(...), reg_no: str = Form(...), email: str = Form(...), contact: str = Form(...), parent_name: str = Form(...), parent_contact: str = Form(...), res_type: str = Form(...), file: UploadFile = File(None)):
    try:
        safe_uid = get_safe_prefix(user_id)
        t_details = f"{safe_uid}_student_details"
        encoded_img = None
        if file and file.filename:
            contents = await file.read()
            ext = file.filename.split('.')[-1].lower()
            encoded_img = f"data:image/{ext};base64,{base64.b64encode(contents).decode('utf-8')}"
        with engine.begin() as conn:
            if encoded_img:
                conn.execute(text(f"""
                    INSERT INTO {t_details} (reg_no, email, contact, parent_name, parent_contact, res_type, photo_data) 
                    VALUES (:r, :e, :c, :pn, :pc, :rt, :pd) 
                    ON CONFLICT (reg_no) 
                    DO UPDATE SET email = EXCLUDED.email, contact = EXCLUDED.contact, parent_name = EXCLUDED.parent_name, parent_contact = EXCLUDED.parent_contact, res_type = EXCLUDED.res_type, photo_data = EXCLUDED.photo_data
                """), {"r": reg_no.strip(), "e": email, "c": contact, "pn": parent_name, "pc": parent_contact, "rt": res_type, "pd": encoded_img})
            else:
                conn.execute(text(f"""
                    INSERT INTO {t_details} (reg_no, email, contact, parent_name, parent_contact, res_type) 
                    VALUES (:r, :e, :c, :pn, :pc, :rt) 
                    ON CONFLICT (reg_no) 
                    DO UPDATE SET email = EXCLUDED.email, contact = EXCLUDED.contact, parent_name = EXCLUDED.parent_name, parent_contact = EXCLUDED.parent_contact, res_type = EXCLUDED.res_type
                """), {"r": reg_no.strip(), "e": email, "c": contact, "pn": parent_name, "pc": parent_contact, "rt": res_type})
        return {"success": True, "message": "Student profile saved successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail="Server Error: " + str(e))

@app.get("/manifest.json")
def get_manifest():
    manifest_path = os.path.join(BASE_DIR, "manifest.json")
    if os.path.exists(manifest_path):
        return FileResponse(manifest_path, media_type="application/json")
    return {"error": "manifest.json file not found in root directory"}

# ==========================================
# FRONTEND UI ROUTE (LINKED TO index.html)
# ==========================================
@app.get("/", response_class=HTMLResponse)
def home():
    html_path = os.path.join(BASE_DIR, "index.html")
    if not os.path.exists(html_path):
        raise HTTPException(status_code=404, detail="index.html not found in root directory")
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), status_code=200)