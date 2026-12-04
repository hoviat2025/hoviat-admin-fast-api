"""Plan content selection independently of the database ID that survives."""
import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit


LOCATION_FIELDS = (
    "address", "postal_code", "city", "city_id", "state", "state_id",
    "country_code", "latitude", "longitude",
)
CONTACT_FIELDS = ("title", "type", "value", "platform", "display_order", "is_visible")
PROVENANCE_KEY = "duplicate_content_sources"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def positive_id(value):
    raw = str(value)
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,18}", raw) else None


def channel_key(value):
    value = str(value or "").strip().lower().lstrip("@")
    if re.fullmatch(r"-100[1-9][0-9]{0,18}", value):
        value = value[4:]
    if positive_id(value):
        return f"id:{value}"
    if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", value):
        return f"name:{value}"
    return None


def telegram_position(row):
    if row.get("source") != "telegram":
        return [], None
    external = str(row.get("external_id") or "").split(":")
    channel, message = (channel_key(external[0]), positive_id(external[1])) if len(external) in (3, 4) else (None, None)
    keys = {channel} if channel else set()
    data = row.get("import_data")
    data = data if isinstance(data, dict) else {}
    metadata = data.get("metadata")
    ref = metadata.get("source_ref") if isinstance(metadata, dict) else None
    sources = data.get("sources")
    matches = [s for s in sources if isinstance(s, dict) and s.get("source_ref") == ref] if ref and isinstance(sources, list) else []
    if len(matches) != 1:
        return sorted(keys), message
    source = matches[0]
    structured_message = positive_id(source.get("message_id"))
    structured_keys = {channel_key(source.get(k)) for k in ("channel_id", "channel_username")} - {None}
    try:
        url = urlsplit(source.get("message_url") or source.get("source_url") or "")
    except (TypeError, ValueError, AttributeError):
        url = urlsplit("")
    if url.scheme == "https" and url.netloc.lower() in ("t.me", "telegram.me"):
        path = re.fullmatch(r"/(?:(?:s/)?([a-zA-Z][a-zA-Z0-9_]*)|c/([1-9][0-9]*))/([1-9][0-9]*)/?", url.path)
        if path:
            structured_keys.add(channel_key(path[1] or path[2]))
            url_message = positive_id(path[3])
            if structured_message and url_message != structured_message:
                return [], None
            structured_message = structured_message or url_message
    if message and structured_message and message != structured_message:
        return [], None
    keys.update(structured_keys - {None})
    if any(sum(key.startswith(prefix) for key in keys) > 1 for prefix in ("id:", "name:")):
        return [], None
    return sorted(keys), message or structured_message


def has_value(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def phone_key(value):
    value = value.strip()
    if not re.fullmatch(r"\+?[\d\s().-]+", value):
        return value
    digits = "".join(str(int(char)) for char in value if char.isdecimal())
    if value.startswith("+"):
        return "+" + digits
    if digits.startswith("00"):
        return "+" + digits[2:]
    return digits or value


def contact_method(contact):
    """Keep contact methods distinct even if they use the same number."""
    kind = contact["type"]
    platform = (contact.get("platform") or "").strip().casefold()
    title = re.sub(r"[\s_\-\u200c]+", "", contact["title"].casefold())
    if not platform or (kind == "phone" and platform in {"phone", "mobile", "landline"}):
        if title in {"sms", "textmessage", "پیامک", "اساماس"}:
            return "sms"
        if title in {"whatsapp", "واتساپ", "واتسپ"}:
            return "whatsapp"
        if kind == "url" and title in {"website", "web", "وبسایت", "سایت", "وبگاه"}:
            return "website"
        return "phones" if kind == "phone" else f"type:{kind}"
    return {"web": "website", "text": "sms", "text_message": "sms",
            "email": "type:email", "url": "type:url", "username": "type:username"}.get(platform, platform)


def contact_value_key(contact):
    value = contact["value"].strip()
    if contact["type"] == "phone":
        return phone_key(value)
    return value


def timestamp(value):
    if value:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed
        except (TypeError, ValueError):
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def candidate(record, field, value, *, legacy_location=None):
    row = record["service"]
    channels, message_id = telegram_position(row)
    evidence = {"id": row["id"], "channels": channels, "message_id": message_id,
                "updated_at": row.get("updated_at"), "created_at": row.get("created_at")}
    digest = fingerprint(value)
    data = row.get("import_data")
    prior = data.get(PROVENANCE_KEY, {}) if isinstance(data, dict) else {}
    saved = prior.get(field) if isinstance(prior, dict) else None
    if legacy_location is not None and field == "google_maps_url" and saved is None:
        old_location = prior.get("location") if isinstance(prior, dict) else None
        if (isinstance(old_location, dict) and isinstance(old_location.get("evidence"), dict)
                and old_location.get("digest") == fingerprint(legacy_location)):
            evidence = old_location["evidence"]
    if isinstance(saved, dict):
        matches_legacy = field == "location" and legacy_location is not None and saved.get("digest") == fingerprint(legacy_location)
        if (saved.get("digest") == digest or matches_legacy) and isinstance(saved.get("evidence"), dict):
            evidence = saved["evidence"]
        else:
            # An edit replaced a previously selected value. Its timestamp is
            # more meaningful than the original import identity for that value.
            evidence.update(channels=[], message_id=None)
    return value, evidence


def choose(candidates):
    """Take the latest post per known channel, then compare channel winners by time."""
    names = {}
    for _, evidence in candidates:
        channels = evidence["channels"]
        if len(channels) == 2:
            names.setdefault(channels[1], set()).add(channels[0])
    winners = {}

    def time_key(item):
        evidence = item[1]
        created = timestamp(evidence["created_at"])
        updated = timestamp(evidence["updated_at"] or evidence["created_at"])
        return updated, created, evidence["id"]

    used_messages = False
    for value, evidence in candidates:
        channels = evidence["channels"]
        channel = channels[0] if channels else None
        aliases = names.get(channel, set())
        if len(aliases) == 1:
            channel = next(iter(aliases))
        message = evidence["message_id"]
        key = (channel, None) if channel and message else (None, evidence["id"])
        item = (value, evidence)
        previous = winners.get(key)
        if previous and channel and message:
            old_message = previous[1]["message_id"]
            used_messages |= message != old_message
            if (message, time_key(item)) <= (old_message, time_key(previous)):
                continue
        winners[key] = item
    value, evidence = max(winners.values(), key=time_key)
    basis = "timestamp"
    if used_messages:
        basis = "message_id" if len(winners) == 1 else "mixed"
    return value, evidence, basis


def compatible_location(primary, other):
    # A newer city/postcode can signal a move even when the new street is absent.
    return all(not (has_value(primary[k]) and has_value(other[k])) or
               str(primary[k]).strip().casefold() == str(other[k]).strip().casefold()
               for k in ("country_code", "state", "city", "postal_code", "city_id", "state_id"))


def has_address_text(location):
    address = location["address"]
    return has_value(address) and not re.fullmatch(r"https?://\S+", address.strip(), flags=re.IGNORECASE)


def compatible_map(location, donor):
    if not compatible_location(location, donor):
        return False
    if has_address_text(location) and has_address_text(donor):
        if location["address"].strip().casefold() != donor["address"].strip().casefold():
            return False
    return all(location[key] is None or donor[key] is None or location[key] == donor[key]
               for key in ("latitude", "longitude"))


def merge_content(records, keeper):
    """Return the exact values to display in preview and persist on approval."""
    base = keeper["service"]
    changes, preview, provenance = {}, {}, {}

    def select_value(field, current, candidates, preferred=None):
        if not candidates:
            return current
        value, evidence, basis = choose(candidates)
        if preferred is not None and not preferred(value):
            fallback = [item for item in candidates if preferred(item[0]) and compatible_location(value, item[0])]
            if fallback:
                value, evidence, basis = choose(fallback)
                basis = "address_fallback"
        preview[field] = {"value": value, "record_id": evidence["id"], "basis": basis,
                          "message_id": evidence["message_id"]}
        provenance[field] = {"digest": fingerprint(value), "evidence": evidence}
        return value

    for field in ("name", "description"):
        values = [(r, r["service"].get(field)) for r in records]
        if field == "description":
            candidates = [candidate(r, field, {"description": value, "description_original": r["service"].get("description_original")})
                          for r, value in values if has_value(value)]
            current = {key: base.get(key) for key in ("description", "description_original")}
            chosen = select_value(field, current, candidates)
            changes.update({key: value for key, value in chosen.items() if value != current[key]})
        else:
            current = base.get(field)
            chosen = select_value(field, current, [candidate(r, field, value) for r, value in values if has_value(value)])
            if chosen != current:
                changes[field] = chosen

    def location(record):
        return {key: record["service"].get(key) for key in LOCATION_FIELDS}

    locations, maps = [], []
    for record in records:
        fields = location(record)
        link = record["service"].get("google_maps_url")
        legacy_location = {**fields, "google_maps_url": link}
        if not has_address_text(fields):
            fields["address"] = None
        if any(map(has_value, fields.values())):
            locations.append(candidate(record, "location", fields, legacy_location=legacy_location))
        if has_value(link):
            maps.append((fields, candidate(record, "google_maps_url", link, legacy_location=legacy_location)))

    current_location = location(keeper)
    chosen_location = select_value("location", {}, locations, has_address_text)
    # A map URL is never evidence that address text exists. Select it
    # independently, excluding links attached to a conflicting location.
    changes.update({key: value for key, value in chosen_location.items() if value != current_location[key]})
    if not chosen_location and current_location["address"] is not None:
        changes["address"] = None
    compatible_maps = [item for fields, item in maps if compatible_map(chosen_location or current_location, fields)]
    chosen_map = select_value("google_maps_url", None, compatible_maps)
    if chosen_map != base.get("google_maps_url"):
        changes["google_maps_url"] = chosen_map

    by_method = {}
    keeper_contacts = {}
    for record in records:
        contacts = {}
        for contact in record["contacts"]:
            method = contact_method(contact)
            if record is keeper:
                keeper_contacts.setdefault(method, []).append(contact)
            if has_value(contact["value"]):
                contacts.setdefault(method, []).append({key: contact[key] for key in CONTACT_FIELDS})
        for method, entries in contacts.items():
            by_method.setdefault(method, []).append((record, entries))

    contact_changes = []
    other_contacts = {}
    for method, candidates in sorted(by_method.items()):
        field = "phones" if method == "phones" else f"contacts:{method}"
        current = keeper_contacts.get(method, [])
        entries = select_value(field, [], [candidate(r, field, rows) for r, rows in candidates])
        hidden = {contact_value_key(c) for _, rows in candidates for c in rows if not c["is_visible"]}
        unique = {}
        for contact in entries:
            key = contact_value_key(contact)
            unique.setdefault(key, {**contact, "is_visible": key not in hidden})
        selected = list(unique.values())
        preview[field]["value"] = selected
        provenance[field]["digest"] = fingerprint(selected)
        if method != "phones":
            other_contacts[method] = preview.pop(field)
        if selected != [{key: c[key] for key in CONTACT_FIELDS} for c in current]:
            contact_changes.append(([c["id"] for c in current], selected))
    if other_contacts:
        preview["other_contacts"] = other_contacts
    return changes, contact_changes, preview, provenance
