"""Accounts HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db
from database import UserInformation
from typing import List
import utils
from api_schemas import TokenResponse, UserAuthRequest, UserCreate, UserResponse, UserUpdate

router = APIRouter()

@router.post("/register", response_model=TokenResponse)
def register(user_data: UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.email == user_data.email).first()
    if db_user:
        return TokenResponse(token=None, message="邮箱已被注册，请直接登录", code=400)

    try:
        hashed_pwd = utils.get_password_hash(user_data.password)

        new_user = UserInformation(
            email=user_data.email,
            password=hashed_pwd,
            name=user_data.name,
            gender=user_data.gender,
            age=user_data.age
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        access_token = utils.create_access_token(data={"sub": new_user.email, "user_id": new_user.id})

        return TokenResponse(token=access_token, message="注册成功", code=200, user_id=new_user.id)
    except Exception as e:
        db.rollback()
        return TokenResponse(token=None, message="服务器错误，请稍后重试", code=500)


@router.post("/login", response_model=TokenResponse)
def login(user_data: UserAuthRequest, db: Session = Depends(get_db)):
    user = db.query(UserInformation).filter(UserInformation.email == user_data.email).first()

    if not user or not utils.verify_password(user_data.password, user.password):
        return TokenResponse(token=None, message="账号或密码错误", code=401)

    access_token = utils.create_access_token(data={"sub": user.email, "user_id": user.id})

    return TokenResponse(token=access_token, message="登录成功", code=200, user_id=user.id)


@router.post("/users", response_model=UserResponse)
def create_user(user: UserCreate, db: Session = Depends(get_db)):
    values = user.model_dump()
    values["password"] = utils.get_password_hash(values["password"])
    db_user = UserInformation(**values)
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user


@router.get("/users/{user_id}", response_model=UserResponse)
def get_user(user_id: int, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@router.get("/users", response_model=List[UserResponse])
def get_users(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    users = db.query(UserInformation).offset(skip).limit(limit).all()
    return users


@router.put("/users/{user_id}", response_model=UserResponse)
def update_user(user_id: int, user: UserUpdate, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")

    for key, value in user.dict(exclude_unset=True).items():
        setattr(db_user, key, value)

    db.commit()
    db.refresh(db_user)
    return db_user


@router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")

    db.delete(db_user)
    db.commit()
    return {"message": "User deleted successfully"}
