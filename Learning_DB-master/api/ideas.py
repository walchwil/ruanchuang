"""Ideas HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db
from database import EliteIdeaCard, EliteIdeaCase, ExternalResource
from typing import List
from api_schemas import EliteIdeaCardCreate, EliteIdeaCardResponse, EliteIdeaCardUpdate, EliteIdeaCaseCreate, EliteIdeaCaseResponse, EliteIdeaCaseUpdate, ExternalResourceCreate, ExternalResourceResponse, ExternalResourceUpdate

router = APIRouter()

@router.post("/elite-idea-cards", response_model=EliteIdeaCardResponse)
def create_elite_idea_card(card: EliteIdeaCardCreate, db: Session = Depends(get_db)):
    db_card = EliteIdeaCard(**card.dict())
    db.add(db_card)
    db.commit()
    db.refresh(db_card)
    return db_card


@router.get("/elite-idea-cards/{card_id}", response_model=EliteIdeaCardResponse)
def get_elite_idea_card(card_id: int, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")
    return db_card


@router.get("/elite-idea-cards", response_model=List[EliteIdeaCardResponse])
def get_elite_idea_cards(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    cards = db.query(EliteIdeaCard).offset(skip).limit(limit).all()
    return cards


@router.put("/elite-idea-cards/{card_id}", response_model=EliteIdeaCardResponse)
def update_elite_idea_card(card_id: int, card: EliteIdeaCardUpdate, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")

    for key, value in card.dict(exclude_unset=True).items():
        setattr(db_card, key, value)

    db.commit()
    db.refresh(db_card)
    return db_card


@router.delete("/elite-idea-cards/{card_id}")
def delete_elite_idea_card(card_id: int, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")

    db.delete(db_card)
    db.commit()
    return {"message": "Elite idea card deleted successfully"}


@router.post("/elite-idea-cases", response_model=EliteIdeaCaseResponse)
def create_elite_idea_case(case: EliteIdeaCaseCreate, db: Session = Depends(get_db)):
    db_case = EliteIdeaCase(**case.dict())
    db.add(db_case)
    db.commit()
    db.refresh(db_case)
    return db_case


@router.get("/elite-idea-cases/{case_id}", response_model=EliteIdeaCaseResponse)
def get_elite_idea_case(case_id: int, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")
    return db_case


@router.get("/elite-idea-cases", response_model=List[EliteIdeaCaseResponse])
def get_elite_idea_cases(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    cases = db.query(EliteIdeaCase).offset(skip).limit(limit).all()
    return cases


@router.put("/elite-idea-cases/{case_id}", response_model=EliteIdeaCaseResponse)
def update_elite_idea_case(case_id: int, case: EliteIdeaCaseUpdate, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")

    for key, value in case.dict(exclude_unset=True).items():
        setattr(db_case, key, value)

    db.commit()
    db.refresh(db_case)
    return db_case


@router.delete("/elite-idea-cases/{case_id}")
def delete_elite_idea_case(case_id: int, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")

    db.delete(db_case)
    db.commit()
    return {"message": "Elite idea case deleted successfully"}


@router.post("/external-resources", response_model=ExternalResourceResponse)
def create_external_resource(resource: ExternalResourceCreate, db: Session = Depends(get_db)):
    db_resource = ExternalResource(**resource.dict())
    db.add(db_resource)
    db.commit()
    db.refresh(db_resource)
    return db_resource


@router.get("/external-resources/{resource_id}", response_model=ExternalResourceResponse)
def get_external_resource(resource_id: int, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")
    return db_resource


@router.get("/external-resources", response_model=List[ExternalResourceResponse])
def get_external_resources(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    resources = db.query(ExternalResource).offset(skip).limit(limit).all()
    return resources


@router.put("/external-resources/{resource_id}", response_model=ExternalResourceResponse)
def update_external_resource(resource_id: int, resource: ExternalResourceUpdate, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")

    for key, value in resource.dict(exclude_unset=True).items():
        setattr(db_resource, key, value)

    db.commit()
    db.refresh(db_resource)
    return db_resource


@router.delete("/external-resources/{resource_id}")
def delete_external_resource(resource_id: int, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")

    db.delete(db_resource)
    db.commit()
    return {"message": "External resource deleted successfully"}
