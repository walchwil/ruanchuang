"""Notes HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db
from database import UserScreenshot, AssociationBrief, ScholarNote
from typing import List
from api_schemas import AssociationBriefCreate, AssociationBriefResponse, AssociationBriefUpdate, ScholarNoteCreate, ScholarNoteResponse, ScholarNoteUpdate, UserScreenshotCreate, UserScreenshotResponse, UserScreenshotUpdate

router = APIRouter()

@router.post("/user-screenshots", response_model=UserScreenshotResponse)
def create_user_screenshot(screenshot: UserScreenshotCreate, db: Session = Depends(get_db)):
    db_screenshot = UserScreenshot(**screenshot.dict())
    db.add(db_screenshot)
    db.commit()
    db.refresh(db_screenshot)
    return db_screenshot


@router.get("/user-screenshots/{screenshot_id}", response_model=UserScreenshotResponse)
def get_user_screenshot(screenshot_id: int, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")
    return db_screenshot


@router.get("/user-screenshots", response_model=List[UserScreenshotResponse])
def get_user_screenshots(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    screenshots = db.query(UserScreenshot).offset(skip).limit(limit).all()
    return screenshots


@router.put("/user-screenshots/{screenshot_id}", response_model=UserScreenshotResponse)
def update_user_screenshot(screenshot_id: int, screenshot: UserScreenshotUpdate, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")

    for key, value in screenshot.dict(exclude_unset=True).items():
        setattr(db_screenshot, key, value)

    db.commit()
    db.refresh(db_screenshot)
    return db_screenshot


@router.delete("/user-screenshots/{screenshot_id}")
def delete_user_screenshot(screenshot_id: int, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")

    db.delete(db_screenshot)
    db.commit()
    return {"message": "User screenshot deleted successfully"}


@router.post("/association-briefs", response_model=AssociationBriefResponse)
def create_association_brief(brief: AssociationBriefCreate, db: Session = Depends(get_db)):
    db_brief = AssociationBrief(**brief.dict())
    db.add(db_brief)
    db.commit()
    db.refresh(db_brief)
    return db_brief


@router.get("/association-briefs/{brief_id}", response_model=AssociationBriefResponse)
def get_association_brief(brief_id: int, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")
    return db_brief


@router.get("/association-briefs", response_model=List[AssociationBriefResponse])
def get_association_briefs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    briefs = db.query(AssociationBrief).offset(skip).limit(limit).all()
    return briefs


@router.put("/association-briefs/{brief_id}", response_model=AssociationBriefResponse)
def update_association_brief(brief_id: int, brief: AssociationBriefUpdate, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")

    for key, value in brief.dict(exclude_unset=True).items():
        setattr(db_brief, key, value)

    db.commit()
    db.refresh(db_brief)
    return db_brief


@router.delete("/association-briefs/{brief_id}")
def delete_association_brief(brief_id: int, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")

    db.delete(db_brief)
    db.commit()
    return {"message": "Association brief deleted successfully"}


@router.post("/scholar-notes", response_model=ScholarNoteResponse)
def create_scholar_note(note: ScholarNoteCreate, db: Session = Depends(get_db)):
    db_note = ScholarNote(**note.dict())
    db.add(db_note)
    db.commit()
    db.refresh(db_note)
    return db_note


@router.get("/scholar-notes/{note_id}", response_model=ScholarNoteResponse)
def get_scholar_note(note_id: int, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")
    return db_note


@router.get("/scholar-notes", response_model=List[ScholarNoteResponse])
def get_scholar_notes(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    notes = db.query(ScholarNote).offset(skip).limit(limit).all()
    return notes


@router.put("/scholar-notes/{note_id}", response_model=ScholarNoteResponse)
def update_scholar_note(note_id: int, note: ScholarNoteUpdate, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")

    for key, value in note.dict(exclude_unset=True).items():
        setattr(db_note, key, value)

    db.commit()
    db.refresh(db_note)
    return db_note


@router.delete("/scholar-notes/{note_id}")
def delete_scholar_note(note_id: int, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")

    db.delete(db_note)
    db.commit()
    return {"message": "Scholar note deleted successfully"}
