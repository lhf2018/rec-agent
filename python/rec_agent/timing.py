"""User-explicit proactive delivery restrictions; cannot relax global policy."""
import json
from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rec_agent.timeutil import to_utc, utc_now


class DeliveryPreferences(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool = True
    utc_offset_minutes: int = Field(default=480, ge=-720, le=840)
    max_per_day: int = Field(default=10, ge=1, le=10)
    cooldown_minutes: int = Field(default=0, ge=0, le=10080)
    quiet_hours: list[list[int]] = Field(default_factory=list, max_length=8)
    preferred_hours: list[list[int]] = Field(default_factory=list, max_length=8)

    @field_validator('quiet_hours', 'preferred_hours')
    @classmethod
    def windows(cls, values):
        if any(len(v) != 2 or any(type(h) is not int for h in v) or not 0 <= v[0] <= 23 or not 1 <= v[1] <= 24 or v[0] == v[1] for v in values):
            raise ValueError('invalid_hour_window')
        return values


def preferences_from_memories(memories):
    result = DeliveryPreferences().model_dump()
    for memory in memories:
        if memory['memory_type'] == 'instruction' and memory['content']['key'] == 'delivery_preferences':
            result.update(json.loads(memory['content']['value']))
    return DeliveryPreferences.model_validate(result).model_dump()


def check_timing(snapshot, scene):
    p = snapshot.delivery_preferences
    if not p or not snapshot.delivery_preferences_explicit:
        return None
    if not p['enabled']:
        return 'personal_timing_paused'
    clock = to_utc(scene.occurred_at) or utc_now()
    local = clock + timedelta(minutes=p['utc_offset_minutes'])
    hour = local.hour + local.minute / 60
    def inside(window):
        start, end = window
        return start <= hour < end if start < end else hour >= start or hour < end
    if any(inside(w) for w in p['quiet_hours']):
        return 'personal_quiet_hours'
    if p['preferred_hours'] and not any(inside(w) for w in p['preferred_hours']):
        return 'outside_personal_window'
    if snapshot.runtime.delivery_count_in_window >= p['max_per_day']:
        return 'personal_frequency_cap'
    last = to_utc(snapshot.runtime.last_success_at)
    if last and p['cooldown_minutes'] > 0 and clock - last < timedelta(minutes=p['cooldown_minutes']):
        return 'personal_cooldown'
    return None
