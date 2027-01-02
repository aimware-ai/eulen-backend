"""What a long piece of work is doing, in words a caller can show as they come.

A Deep Research run and a Council session publish what they do as facts (`agent.trail`,
`agent.council_trail`), and the app's clients word them. A caller of the Kit has no such client, so
the words are here: the app's own, in the language of the question, one line a step, in the
channel each protocol has for reasoning.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from eulen.accounts.copy import LocalisedText
from eulen.accounts.models import Language
from eulen.kit.sources import titled

_PLAN: Final = LocalisedText(en="Looking into:", ar="البحث في:")
_SEARCHING: Final = LocalisedText(en="Searching for “{text}”", ar="البحث عن «{text}»")
_READING: Final = LocalisedText(en="Reading: {text}", ar="قراءة: {text}")
_STATES: Final[Mapping[str, LocalisedText]] = {
    "supported": LocalisedText(en="Found sources that support this.", ar="وُجدت مصادر تدعم هذا."),
    "open": LocalisedText(
        en="Nothing solid yet. It may be looked at again.",
        ar="لا شيء مؤكد بعد. قد يُبحث فيه مرة أخرى.",
    ),
    "unresolved": LocalisedText(
        en="No solid support found. The report will say so.",
        ar="لم يُعثر على ما يدعمه بوضوح، وسيذكر التقرير ذلك.",
    ),
}
_WRITING_REPORT: Final = LocalisedText(en="Writing the report", ar="كتابة التقرير")
_CONVENED: Final = LocalisedText(en="Forming independent views", ar="تكوين آراء مستقلة")
_WRITING_ANSWER: Final = LocalisedText(en="Writing the answer", ar="كتابة الإجابة")
_VIEWS: Final[Mapping[str, LocalisedText]] = {
    "precision": LocalisedText(en="The precise view", ar="الرأي الدقيق"),
    "lateral": LocalisedText(en="The lateral view", ar="الرأي غير المألوف"),
    "practical": LocalisedText(en="The practical view", ar="الرأي العملي"),
    "skeptic": LocalisedText(en="The skeptical view", ar="الرأي المتشكك"),
}
_VIEW: Final = LocalisedText(en="A view", ar="أحد الآراء")
_TOOK_SHAPE: Final = LocalisedText(en="Formed.", ar="اكتمل.")
_REVIEWED: Final = LocalisedText(en="Reviewed the other views.", ar="راجع الآراء الأخرى.")


class Narrator:
    """Words one piece of work's steps, and remembers what a later step needs of an earlier one."""

    def __init__(self, language: Language) -> None:
        self._language = language
        self._views: dict[str, str] = {}

    def research(self, step: Mapping[str, Any]) -> str | None:
        """A Deep Research step as a line, or `None` for one this release has no words for."""
        match step.get("kind"):
            case "plan":
                asked = [str(part["text"]) for part in step.get("sub_questions") or ()]
                return self._line("\n".join([self._say(_PLAN), *(f"- {text}" for text in asked)]))
            case "searching":
                return self._line(self._say(_SEARCHING).replace("{text}", str(step.get("query"))))
            case "source":
                title = titled(str(step.get("title")), self._language)
                return self._line(self._say(_READING).replace("{text}", title))
            case "note":
                said = step.get("text")
                if not said:
                    state = _STATES.get(str(step.get("state")))
                    said = self._say(state) if state is not None else None
                return self._line(str(said)) if said else None
            case "writing":
                return self._line(self._say(_WRITING_REPORT))
        return None

    def council(self, step: Mapping[str, Any]) -> str | None:
        """A Council step as a line, or `None` for one this release has no words for."""
        match step.get("kind"):
            case "convened":
                for view in step.get("perspectives") or ():
                    label = _VIEWS.get(str(view["label"]), _VIEW)
                    self._views[str(view["id"])] = self._say(label)
                return self._line(self._say(_CONVENED))
            case "take":
                return self._of_view(step, step.get("conclusion") or self._say(_TOOK_SHAPE))
            case "review":
                return self._of_view(step, step.get("note") or self._say(_REVIEWED))
            case "writing":
                return self._line(self._say(_WRITING_ANSWER))
        return None

    def _of_view(self, step: Mapping[str, Any], said: str) -> str:
        view = self._views.get(str(step.get("perspective_id")), self._say(_VIEW))
        return self._line(f"{view}: {said}")

    def _say(self, text: LocalisedText) -> str:
        return text.resolve(self._language)

    @staticmethod
    def _line(text: str) -> str:
        return f"{text}\n\n"


__all__ = ["Narrator"]
