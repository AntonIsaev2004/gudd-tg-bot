"""Общая модель карточки недвижимости."""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Property:
    id: int
    title: str
    price: str
    area: float
    location: str
    rooms: str
    teaser: str
    description: str
    features: tuple
    photos: tuple
    sale_price: Optional[str] = None
    rent_button_text: str = ""
    sale_button_text: str = ""
    rent_enabled: bool = True
    sale_enabled: bool = True

    @property
    def display_name(self):
        """Имя для управления и подтверждений, когда заголовок карточки отключён."""
        return self.title or self.location
