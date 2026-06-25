"""Agent-facing API — login, view own jobs, change password, stats."""
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, case

from api.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    create_access_token,
    get_current_agent,
    hash_password,
    verify_password,
)
from api.db.base import get_db
from api.models.user import User
from api.models.recording_job import RecordingJob
from api.limiter import limiter

router = APIRouter()


# ── Schemas ───────────────────────────────────────────────────────────

class AgentLoginRequest(BaseModel):
    email: str
    password: str

class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


# ── Auth endpoints ────────────────────────────────────────────────────

@router.post("/login")
@limiter.limit("5/15minutes")
async def agent_login(
    request: Request, body: AgentLoginRequest, response: Response,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(User).where(User.email == body.email, User.active == True)
    )
    user = result.scalar_one_or_none()
    if not user or not user.password_hash:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    token = create_access_token(
        {"sub": str(user.id), "type": "agent"},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    response.set_cookie(
        key="agent_token", value=token, httponly=True, samesite="lax",
        secure=False, max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    return {"message": "Logged in", "full_name": user.full_name, "email": user.email}


@router.post("/logout")
async def agent_logout(response: Response):
    response.delete_cookie("agent_token")
    return {"message": "Logged out"}


@router.get("/me")
async def agent_me(user: User = Depends(get_current_agent)):
    return {
        "id": str(user.id), "full_name": user.full_name, "email": user.email,
        "extension": user.extension, "company": user.company or "",
    }


# ── Password change ──────────────────────────────────────────────────

@router.put("/password")
async def change_password(
    body: PasswordChangeRequest, user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
):
    if not user.password_hash:
        raise HTTPException(status_code=400, detail="No password set")
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if len(body.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    user.password_hash = hash_password(body.new_password)
    await db.commit()
    return {"message": "Password updated successfully"}


# ── Stats ─────────────────────────────────────────────────────────────

@router.get("/stats")
async def agent_stats(
    user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
):
    """Dashboard stats for this agent."""
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())
    month_start = today_start.replace(day=1)

    base = select(func.count()).select_from(RecordingJob).where(
        RecordingJob.matched_user_id == user.id
    )

    total = (await db.execute(base)).scalar() or 0
    today = (await db.execute(
        base.where(RecordingJob.created_at >= today_start)
    )).scalar() or 0
    this_week = (await db.execute(
        base.where(RecordingJob.created_at >= week_start)
    )).scalar() or 0
    this_month = (await db.execute(
        base.where(RecordingJob.created_at >= month_start)
    )).scalar() or 0
    completed = (await db.execute(
        base.where(RecordingJob.status == "completed")
    )).scalar() or 0

    # Average confidence
    avg_conf_result = await db.execute(
        select(func.avg(RecordingJob.speaker_confidence_score)).where(
            RecordingJob.matched_user_id == user.id,
            RecordingJob.speaker_confidence_score.isnot(None),
        )
    )
    avg_confidence = avg_conf_result.scalar()

    # Latest call
    latest_result = await db.execute(
        select(RecordingJob.created_at).where(
            RecordingJob.matched_user_id == user.id
        ).order_by(RecordingJob.created_at.desc()).limit(1)
    )
    latest = latest_result.scalar()

    return {
        "total_calls": total,
        "calls_today": today,
        "calls_this_week": this_week,
        "calls_this_month": this_month,
        "completed": completed,
        "completion_rate": round(completed / total, 2) if total > 0 else 0,
        "avg_confidence": round(avg_confidence, 2) if avg_confidence else None,
        "latest_call": latest.isoformat() if latest else None,
    }


# ── Jobs ──────────────────────────────────────────────────────────────

def _job_out(job: RecordingJob) -> dict:
    # Calculate duration from started_at to completed_at
    duration_seconds = None
    if job.started_at and job.completed_at:
        delta = job.completed_at - job.started_at
        duration_seconds = int(delta.total_seconds())

    return {
        "id": str(job.id),
        "phone_number": job.phone_number,
        "status": job.status,
        "speaker_confidence_score": job.speaker_confidence_score,
        "detected_language": job.detected_language,
        "language_code": job.language_code,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "summary_html": job.summary_html,
        "transcript_html": job.transcript_html,
        "error_message": job.error_message,
        "folder_extension": job.folder_extension,
        "call_timestamp": job.call_timestamp,
        "file_size": job.file_size,
        "duration_seconds": duration_seconds,
    }


@router.get("/jobs")
async def list_my_jobs(
    status: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
):
    """List only this agent's jobs with filters."""
    q = (
        select(RecordingJob)
        .where(RecordingJob.matched_user_id == user.id)
        .order_by(RecordingJob.created_at.desc())
    )
    count_q = (
        select(func.count()).select_from(RecordingJob)
        .where(RecordingJob.matched_user_id == user.id)
    )

    if status:
        q = q.where(RecordingJob.status == status)
        count_q = count_q.where(RecordingJob.status == status)
    if search:
        term = f"%{search}%"
        search_filter = or_(
            RecordingJob.phone_number.ilike(term),
            RecordingJob.gcs_object_name.ilike(term),
        )
        q = q.where(search_filter)
        count_q = count_q.where(search_filter)
    if date_from:
        try:
            dt = datetime.fromisoformat(date_from.replace("Z", "+00:00")).replace(tzinfo=None)
            q = q.where(RecordingJob.created_at >= dt)
            count_q = count_q.where(RecordingJob.created_at >= dt)
        except ValueError:
            pass
    if date_to:
        try:
            dt = datetime.fromisoformat(date_to.replace("Z", "+00:00")).replace(tzinfo=None)
            # Add 1 day to include the full end date
            dt = dt + timedelta(days=1)
            q = q.where(RecordingJob.created_at < dt)
            count_q = count_q.where(RecordingJob.created_at < dt)
        except ValueError:
            pass

    total = (await db.execute(count_q)).scalar()
    q = q.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(q)
    jobs = result.scalars().all()

    return {
        "total": total, "page": page, "page_size": page_size,
        "items": [_job_out(j) for j in jobs],
    }


@router.get("/jobs/{job_id}")
async def get_my_job(
    job_id: str, user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
):
    """Get a single job — only if it belongs to this agent."""
    result = await db.execute(
        select(RecordingJob).where(
            RecordingJob.id == uuid.UUID(job_id),
            RecordingJob.matched_user_id == user.id,
        )
    )
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Get prev/next job IDs for navigation
    prev_result = await db.execute(
        select(RecordingJob.id).where(
            RecordingJob.matched_user_id == user.id,
            RecordingJob.created_at > job.created_at,
        ).order_by(RecordingJob.created_at.asc()).limit(1)
    )
    next_result = await db.execute(
        select(RecordingJob.id).where(
            RecordingJob.matched_user_id == user.id,
            RecordingJob.created_at < job.created_at,
        ).order_by(RecordingJob.created_at.desc()).limit(1)
    )
    prev_id = prev_result.scalar()
    next_id = next_result.scalar()

    out = _job_out(job)
    out["prev_job_id"] = str(prev_id) if prev_id else None
    out["next_job_id"] = str(next_id) if next_id else None
    return out
