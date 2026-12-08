"""Canonical location lookup shared by admin and owner writes."""
from sqlalchemy import select, text
from app.core.exceptions import ServiceError
from app.models.city import City
from app.models.country_state import CountryState
from app.modules.services.location import clean_city, fold


class CityLookupError(ServiceError):
    def __init__(self, reason, message, country_code, state, city):
        super().__init__("INVALID_INPUT", message, 422)
        self.details = {"reason": reason, "country_code": country_code, "state": state, "city": city}


class CityRepository:
    def __init__(self, db):
        self.db = db

    async def resolve(self, country_code, state, city):
        cleaned = clean_city(city)
        if not cleaned:
            return None
        if not country_code:
            raise CityLookupError("missing_country", "Choose a country before choosing a city", None, state, cleaned)
        stmt = select(City, CountryState).join(CountryState, City.state_id == CountryState.id).where(
            CountryState.country_code == country_code,
            City.is_active.is_(True), CountryState.is_active.is_(True),
        )
        if state:
            stmt = stmt.where(CountryState.name == state)
        rows = (await self.db.execute(stmt)).all()
        matches = [(c, s) for c, s in rows if fold(cleaned) in {fold(c.name), *(fold(a) for a in c.aliases)}]
        if not matches:
            raise CityLookupError(
                "unknown", "Choose a defined city from the location catalogue; an admin can add a missing city",
                country_code, state, cleaned,
            )
        if len(matches) > 1:
            raise CityLookupError(
                "ambiguous", "Choose a state to distinguish cities with the same name",
                country_code, state, cleaned,
            )
        return matches[0]

    async def active_catalogue(self):
        states = (await self.db.scalars(select(CountryState).where(CountryState.is_active.is_(True))
                                      .order_by(CountryState.country_code, CountryState.name))).all()
        cities = (await self.db.scalars(select(City).where(
            City.is_active.is_(True), City.state_id.in_(state.id for state in states),
        ).order_by(City.name))).all()
        return {
            "states": [{"id": state.id, "country_code": state.country_code, "name": state.name} for state in states],
            "cities": [{"id": city.id, "state_id": city.state_id, "name": city.name, "aliases": city.aliases}
                       for city in cities],
        }

    async def _lock_catalogue(self):
        await self.db.execute(text("SELECT pg_advisory_xact_lock(606125021)"))

    async def create(self, state_id, name, aliases):
        await self._lock_catalogue()
        state = await self.db.get(CountryState, state_id)
        if state is None or not state.is_active:
            raise ServiceError("INVALID_INPUT", "Choose an active state", 422)
        # Serialize catalogue edits so aliases cannot ambiguously overlap.
        name = clean_city(name)
        aliases = list(dict.fromkeys(clean_city(a) for a in aliases if clean_city(a)))
        proposed = {fold(name), *(fold(a) for a in aliases)}
        rows = (await self.db.execute(select(City).where(City.state_id == state_id))).scalars().all()
        if any(proposed & {fold(c.name), *(fold(a) for a in c.aliases)} for c in rows):
            raise ServiceError("CONFLICT_OCCURRED", "A city with this name or alias already exists in this state", 409)
        city = City(state_id=state_id, name=name, aliases=aliases)
        self.db.add(city)
        await self.db.flush()
        return city

    async def add_alias(self, city_id, alias):
        await self._lock_catalogue()
        city = await self.db.get(City, city_id)
        if city is None or not city.is_active:
            raise ServiceError("NOT_FOUND", "Choose an active city", 404)
        state = await self.db.get(CountryState, city.state_id)
        if state is None or not state.is_active:
            raise ServiceError("INVALID_INPUT", "Choose an active state", 422)
        alias = clean_city(alias)
        key = fold(alias)
        if key in {fold(city.name), *(fold(value) for value in city.aliases)}:
            return city, False
        others = (await self.db.scalars(select(City).where(
            City.state_id == city.state_id, City.id != city.id,
        ))).all()
        if any(key in {fold(other.name), *(fold(value) for value in other.aliases)} for other in others):
            raise ServiceError("CONFLICT_OCCURRED", "This name or alias already belongs to another city in this state", 409)
        city.aliases = [*city.aliases, alias]
        await self.db.flush()
        return city, True
