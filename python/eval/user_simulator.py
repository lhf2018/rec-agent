"""Independent synthetic preference model. Never imports the learned scorer."""
import random
from collections import Counter
from datetime import timedelta


class UserSimulator:
    def __init__(self, case, seed, days):
        self.case, self.seed, self.days = case, seed, days
        self.history = []

    def target(self, day, at):
        if self.case.get('weekend_category') and (at + timedelta(hours=8)).weekday() >= 5:
            return self.case['weekend_category']
        if self.case.get('later_category'):
            # Independent preference gradually transitions around the midpoint.
            progress = max(0, min(1, (day / self.days - .35) / .3))
            if random.Random(self.seed + day * 31).random() < progress:
                return self.case['later_category']
        return self.case['category']

    def utility(self, merchant, day, at):
        target = self.target(day, at)
        utility = 3.0 if merchant.category == target else 1.0
        if self.case.get('price_sensitive'):
            utility += max(-2, (38 - min(p.price for p in merchant.products)) / 8)
        history = self.history[-6:]
        if self.case.get('novelty') and merchant.merchant_id not in history:
            utility += self.case['novelty']
        if self.case.get('repeat') and self.history and merchant.merchant_id == self.history[0]:
            utility += self.case['repeat']
        if self.case.get('outlier') and day % 11 == 0 and merchant.category == '香锅':
            utility += 4
        # Common exogenous utility noise, same key for every arm; independent of ranking.
        salt = sum(ord(c) for c in merchant.merchant_id)
        return utility + random.Random(self.seed + day * 997 + salt).uniform(-.15, .15)

    def choose(self, merchants, day, at):
        if self.case.get('sparse') and day % 5:
            return None
        best = max(merchants, key=lambda m:self.utility(m, day, at), default=None)
        if best is None or self.utility(best, day, at) < 2.5:
            return None
        self.history.append(best.merchant_id)
        return best
