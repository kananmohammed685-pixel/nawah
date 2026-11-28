"""
main.py
-------
التطبيق الرئيسي: كل مسارات الـ API (Endpoints) هنا.
للتشغيل:  uvicorn main:app --reload
"""
import os
import uuid

from fastapi import FastAPI, Depends, UploadFile, File, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import Base, engine, get_db, SessionLocal, ON_VERCEL
from models import Variety, Analysis
from seed import seed_if_empty
import ai
import quality

# ---------- الإعدادات ----------
UPLOAD_DIR = "/tmp/uploads" if ON_VERCEL else "uploads"   # على Vercel الكتابة في /tmp فقط
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_SIZE = 5 * 1024 * 1024  # 5 ميجابايت

os.makedirs(UPLOAD_DIR, exist_ok=True)
Base.metadata.create_all(engine)          # ينشئ الجداول إذا مو موجودة
with SessionLocal() as _db:
    seed_if_empty(_db)                    # يعبّي البيانات الأولية

app = FastAPI(title="Nawah - نواة")


# ---------- الصفحات ----------
@app.get("/")
def home():
    return FileResponse("static/index.html")


@app.get("/dashboard")
def dashboard_page():
    return FileResponse("static/dashboard.html")


# ---------- 1) تحليل صورة ----------
@app.post("/api/analyze")
async def analyze(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """يستقبل الصورة، يرسلها للذكاء الاصطناعي، يحفظ النتيجة، ويرجّع معلومات التمرة."""
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(400, "نوع الملف غير مدعوم. ارفعي صورة JPG أو PNG أو WEBP.")
    data = await file.read()
    if len(data) > MAX_SIZE:
        raise HTTPException(400, "الصورة كبيرة جداً (الحد 5 ميجابايت).")

    # حفظ الصورة باسم عشوائي
    ext = file.content_type.split("/")[1]
    path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.{ext}")
    with open(path, "wb") as f:
        f.write(data)

    # الذكاء الاصطناعي يختار من الأنواع الموجودة في القاعدة فقط
    names = [v.name_ar for v in db.query(Variety).all()]
    try:
        result = ai.identify_date(data, file.content_type, names)
    except Exception as e:
        raise HTTPException(502, f"تعذر الاتصال بخدمة الذكاء الاصطناعي: {e}")

    variety = db.query(Variety).filter(Variety.name_ar == result["variety"]).first()

    # الجودة تُحسب بقواعد ثابتة من ملاحظات اللون والشكل والحجم (فقط إذا كانت الصورة تمرة معروفة)
    q = None
    if variety:
        q = quality.grade(result.get("color"), result.get("shape"), result.get("size"))

    analysis = Analysis(image_path=path, ai_variety=result["variety"],
                        ai_confidence=result["confidence"],
                        variety_id=variety.id if variety else None,
                        color_level=result.get("color") if q else None,
                        shape_level=result.get("shape") if q else None,
                        size_level=result.get("size") if q else None,
                        quality_score=q[0] if q else None,
                        quality_grade=q[1] if q else None,
                        is_demo=bool(result.get("demo")))
    db.add(analysis)
    db.commit()

    return {
        "analysis_id": analysis.id,
        "recognized": variety is not None,
        "confidence": result["confidence"],
        "demo": bool(result.get("demo")),      # True = نتيجة تجريبية وليست تحليلاً حقيقياً
        "quality": None if not q else {
            "score": q[0], "grade": q[1],
            "color": result["color"], "shape": result["shape"], "size": result["size"],
        },
        "variety": None if not variety else {
            "name_ar": variety.name_ar,
            "name_en": variety.name_en,
            "calories_per_100g": variety.calories_per_100g,
            "sugar_per_100g": variety.sugar_per_100g,
            "calories_per_date": variety.calories_per_date,
            "description": variety.description,
        },
    }


# ---------- 2) رأي المستخدم ----------
class Feedback(BaseModel):
    correct: bool
    corrected_variety: str | None = None   # النوع الصحيح لو التحليل خاطئ


@app.post("/api/analyses/{aid}/feedback")
def feedback(aid: int, body: Feedback, db: Session = Depends(get_db)):
    analysis = db.get(Analysis, aid)
    if not analysis:
        raise HTTPException(404, "التحليل غير موجود")
    analysis.user_confirmed = body.correct
    analysis.corrected_variety = None if body.correct else body.corrected_variety
    db.commit()
    return {"ok": True}


# ---------- 3) قائمة الأنواع ----------
@app.get("/api/varieties")
def varieties(db: Session = Depends(get_db)):
    return [{"id": v.id, "name_ar": v.name_ar, "name_en": v.name_en,
             "calories_per_100g": v.calories_per_100g,
             "sugar_per_100g": v.sugar_per_100g,
             "calories_per_date": v.calories_per_date,
             "description": v.description} for v in db.query(Variety).all()]


# ---------- 4) الإحصائيات والبيانات ----------
@app.get("/api/stats")
def stats(db: Session = Depends(get_db)):
    total = db.query(Analysis).count()
    answered = db.query(Analysis).filter(Analysis.user_confirmed.isnot(None)).count()
    correct = db.query(Analysis).filter(Analysis.user_confirmed.is_(True)).count()
    return {
        "total_analyses": total,
        "answered": answered,
        "correct": correct,
        "accuracy": round(correct / answered, 3) if answered else None,
    }


@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    """بيانات لوحة المعلومات: كلها تُحسب مباشرة من جدول التحاليل عند كل طلب (بيانات حيّة)."""
    rows = db.query(Analysis).order_by(Analysis.id.desc()).all()
    graded = [a for a in rows if a.quality_grade]

    def count(items, key):
        out = {}
        for a in items:
            k = key(a)
            if k:
                out[k] = out.get(k, 0) + 1
        return out

    by_day = {}
    for a in rows:
        day = a.created_at.strftime("%Y-%m-%d") if a.created_at else None
        if day:
            by_day[day] = by_day.get(day, 0) + 1
    answered = [a for a in rows if a.user_confirmed is not None]
    correct = [a for a in answered if a.user_confirmed]

    return {
        "total": len(rows),
        "graded": len(graded),
        "demo_count": sum(1 for a in rows if a.is_demo),
        "avg_score": round(sum(a.quality_score for a in graded) / len(graded), 1) if graded else None,
        "avg_confidence": round(sum(a.ai_confidence or 0 for a in rows) / len(rows), 2) if rows else None,
        "accuracy": round(len(correct) / len(answered), 3) if answered else None,
        "grades": count(graded, lambda a: a.quality_grade),
        "colors": count(graded, lambda a: a.color_level),
        "shapes": count(graded, lambda a: a.shape_level),
        "sizes": count(graded, lambda a: a.size_level),
        "varieties": count(rows, lambda a: a.ai_variety),
        "by_day": dict(sorted(by_day.items())[-14:]),
        "recent": [{"id": a.id, "variety": a.ai_variety, "grade": a.quality_grade,
                    "score": a.quality_score, "color": a.color_level, "shape": a.shape_level,
                    "size": a.size_level, "demo": bool(a.is_demo),
                    "time": a.created_at.strftime("%Y-%m-%d %H:%M") if a.created_at else ""}
                   for a in rows[:12]],
    }


@app.get("/api/dataset")
def dataset(db: Session = Depends(get_db)):
    """يصدّر الصور اللي أكّدها المستخدم مع التصنيف الصحيح (للتدريب لاحقاً)."""
    rows = db.query(Analysis).filter(Analysis.user_confirmed.isnot(None)).all()
    return [{"image": a.image_path,
             "label": a.ai_variety if a.user_confirmed else a.corrected_variety}
            for a in rows if (a.ai_variety if a.user_confirmed else a.corrected_variety)]


app.mount("/static", StaticFiles(directory="static"), name="static")
