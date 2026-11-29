"""根据验证集先验排序，短名单优先覆盖不同骨干。"""

from .base import Candidate, SelectionContext


class RulePolicy:
    def shortlist(
        self, context: SelectionContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        ranked = sorted(candidates, key=lambda p: (p.val_nmse_db, p.max_bits, p.name))
        first = {}
        for card in ranked:
            first.setdefault(card.architecture, card.name)
        names = list(first.values())
        names.extend(card.name for card in ranked if card.name != first[card.architecture])
        return tuple(names[: context.limit])
