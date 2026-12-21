"""Page 2's form: the video's details, where its files go, and their base name.

The field rules follow leoandjen's NewVideoForm, so what's accepted here is
accepted at Publish: names up to 200 characters, a date, coordinates as
"lat, lon" rounded to 6 places, and at least one album.
"""
from decimal import Decimal, InvalidOperation

from django import forms
from django.core.exceptions import ValidationError

from . import folders

MAX_NAME = 200  # leoandjen's limit for video, album and tag names
SIX_PLACES = Decimal("0.000001")


class PicksField(forms.Field):
    """An album or tag list from Tom Select. Each value is "id:<n>" for one that
    exists in leoandjen, or "new:<name>" for one to create at Publish.

    Cleans to {"ids": [...], "new": [...]}. A new name that matches an existing
    one, ignoring case, becomes that one's id, so leoandjen doesn't collect
    near-duplicates. Repeats are dropped."""
    widget = forms.SelectMultiple

    def __init__(self, *, noun, existing=(), **kwargs):
        self.noun = noun
        self.existing = list(existing)
        super().__init__(**kwargs)

    def to_python(self, value):
        if not value:
            return []
        if isinstance(value, str):
            value = [value]
        return [str(item) for item in value]

    def clean(self, value):
        by_id = {item["id"]: item["name"] for item in self.existing}
        by_name = {item["name"].casefold(): item["id"] for item in self.existing}
        ids, new, seen = [], [], set()
        for item in self.to_python(value):
            kind, _, rest = item.partition(":")
            if kind == "id":
                try:
                    pk = int(rest)
                except ValueError:
                    raise ValidationError(f"That isn't a {self.noun} Casa recognizes.")
                if pk not in by_id:
                    raise ValidationError(f"One of the {self.noun}s you picked isn't in leoandjen any more.")
                if pk not in ids:
                    ids.append(pk)
            elif kind == "new":
                name = " ".join(rest.split())
                if not name:
                    continue
                if len(name) > MAX_NAME:
                    raise ValidationError(f"{self.noun.capitalize()} names can be at most {MAX_NAME} characters.")
                key = name.casefold()
                if key in by_name:
                    if by_name[key] not in ids:
                        ids.append(by_name[key])
                elif key not in seen:
                    seen.add(key)
                    new.append(name)
            else:
                raise ValidationError(f"That isn't a {self.noun} Casa recognizes.")
        if self.required and not ids and not new:
            raise ValidationError(f"Pick at least one {self.noun}, or type a new one.")
        return {"ids": ids, "new": new}


class CoordinatesField(forms.CharField):
    """ "35.780327, -78.628655", as on leoandjen's form. Cleans to (lat, lon)
    Decimals rounded to 6 places, or None. 0, 0 counts as none: leoandjen
    uses it to mean "no location"."""

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return None
        parts = value.split(",")
        if len(parts) != 2:
            raise ValidationError("Enter latitude, longitude, e.g. 35.780327, -78.628655.")
        try:
            lat, lon = (Decimal(part.strip()) for part in parts)
        except InvalidOperation:
            raise ValidationError("The coordinates must be numbers, e.g. 35.780327, -78.628655.")
        if not lat.is_finite() or not lon.is_finite():
            raise ValidationError("The coordinates must be numbers, e.g. 35.780327, -78.628655.")
        if not -90 <= lat <= 90:
            raise ValidationError("Latitude must be between -90 and 90.")
        if not -180 <= lon <= 180:
            raise ValidationError("Longitude must be between -180 and 180.")
        if lat == 0 and lon == 0:
            return None
        return lat.quantize(SIX_PLACES), lon.quantize(SIX_PLACES)


class FolderField(forms.CharField):
    """A folder under VIDEO_PIPELINE_ROOT, as a path relative to it ("" is the root)."""

    def __init__(self, **kwargs):
        super().__init__(required=False, strip=True, **kwargs)

    def clean(self, value):
        value = super().clean(value) or ""
        try:
            return folders.resolve(value)[1]
        except folders.FolderError as exc:
            raise ValidationError(str(exc))


class DetailsForm(forms.Form):
    name = forms.CharField(max_length=MAX_NAME)
    date_shot = forms.DateField(label="Date taken", widget=forms.DateInput(attrs={"type": "date"}))
    description = forms.CharField(required=False, widget=forms.Textarea)
    albums = PicksField(noun="album")
    tags = PicksField(noun="tag", required=False)
    coordinates = CoordinatesField(required=False)
    archive_dir = FolderField()
    plex_dir = FolderField()
    base_name = forms.CharField(max_length=MAX_NAME, label="Base filename")

    def __init__(self, *args, options=None, **kwargs):
        super().__init__(*args, **kwargs)
        options = options or {}
        self.fields["albums"].existing = options.get("albums", [])
        self.fields["tags"].existing = options.get("tags", [])

    def clean_base_name(self):
        return folders.safe_base(self.cleaned_data["base_name"])
