"""Account isolation for every legacy ORM endpoint using get_db.

Queries, relationship loads and bulk mutations receive the same SQL predicate.
Flush validates both ownership changes and cross-account foreign references.
"""
from fastapi import HTTPException
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import with_loader_criteria


def scope_session(db, owner):
    db.info["user_id"] = owner
    import database as models
    direct = [m.class_ for m in models.Base.registry.mappers if hasattr(m.class_, "user_id")]
    criteria = [(model, model.user_id == owner) for model in direct]
    criteria += [
        (models.UserInformation, models.UserInformation.id == owner),
        (models.EliteIdeaCard, models.EliteIdeaCard.daily_brief.has(models.DailyBrief.user_id == owner)),
        (models.EliteIdeaCase, models.EliteIdeaCase.elite_idea_card.has(
            models.EliteIdeaCard.daily_brief.has(models.DailyBrief.user_id == owner))),
        (models.ExternalResource, models.ExternalResource.elite_idea_card.has(
            models.EliteIdeaCard.daily_brief.has(models.DailyBrief.user_id == owner))),
    ]
    by_table = {m.local_table.name: m.class_ for m in models.Base.registry.mappers}

    def constrain(execution):
        if execution.is_orm_statement:
            execution.statement = execution.statement.options(*[
                with_loader_criteria(model, predicate, include_aliases=True) for model, predicate in criteria
            ])
        else:
            raise HTTPException(403, "Unscoped SQL is unavailable to account requests")

    def validate(session, context, instances):
        for obj in session.new | session.dirty | session.deleted:
            state = inspect(obj)
            if isinstance(obj, models.UserInformation):
                if obj in session.new or obj.id != owner:
                    raise HTTPException(403, "Account administration requires service credentials")
            elif hasattr(obj, "user_id"):
                if obj in session.new and obj.user_id is None:
                    obj.user_id = owner
                if obj.user_id != owner or any(value != owner for value in state.attrs.user_id.history.deleted):
                    raise HTTPException(403, "Account ownership cannot be changed")
            for column in state.mapper.columns:
                value = getattr(obj, column.key)
                if value is None:
                    continue
                for fk in column.foreign_keys:
                    target = by_table[fk.column.table.name]
                    # Deleted children may refer to an already deleted parent during a cascade.
                    if obj in session.deleted:
                        continue
                    found = session.execute(select(target).where(getattr(target, fk.column.key) == value).limit(1)).scalar_one_or_none()
                    if found is None:
                        raise HTTPException(403, "Related record is unavailable to this account")
            if isinstance(obj, (models.EliteIdeaCard, models.EliteIdeaCase, models.ExternalResource)):
                link = "daily_brief_id" if isinstance(obj, models.EliteIdeaCard) else "meta_id" if isinstance(obj, models.EliteIdeaCase) else "card_id"
                if getattr(obj, link) is None:
                    raise HTTPException(422, "Owned parent record required")

    event.listen(db, "do_orm_execute", constrain)
    event.listen(db, "before_flush", validate)
