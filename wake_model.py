"""Gaussian naive Bayes for intended wake devices, with conjugate mean updates.

Each device has target/non-target observations. A normal prior worth four samples
shrinks sparse device data toward the shared defaults. Variances are fixed; the
posterior predictive variance includes uncertainty about the mean. Missing signals
are marginalized (contribute no evidence). Election candidates have equal priors.
"""
import math

# feature: (target mean, non-target mean, observation standard deviation)
PRIORS = {'confidence': (.9, .85, .15), 'log_volume': (-4., -4.8, 1.5),
          'delay': (0., .3, .25)}
PRIOR_COUNT = 4


def features(claim, claims):
    values = {}
    if claim.confidence is not None:
        values['confidence'] = claim.confidence
    if claim.volume is not None:
        values['log_volume'] = math.log(max(claim.volume, 1e-6))
    # Use comparable client clocks only when all candidates reported detection time.
    if all(c.heard_at is not None for c in claims):
        values['delay'] = (claim.heard_at - min(c.heard_at for c in claims)) / 1000
    else:
        values['delay'] = claim.claimed_at - min(c.claimed_at for c in claims)
    values["delay"] = min(2., max(0., values["delay"]))
    return values


def log_evidence(values, model):
    score = 0.
    for feature, value in values.items():
        target, other, sigma = PRIORS[feature]
        for label, prior, sign in (('target', target, 1), ('other', other, -1)):
            stat = model.get(label, {}).get(feature, {})
            count, total = stat.get('count', 0), stat.get('sum', 0.)
            mean = (PRIOR_COUNT * prior + total) / (PRIOR_COUNT + count)
            variance = sigma ** 2 * (1 + 1 / (PRIOR_COUNT + count))
            score += sign * (-.5 * math.log(variance) - (value - mean) ** 2 / (2 * variance))
    return score


def probabilities(claims, models):
    scores = [log_evidence(features(c, claims), models.get(c.device_name, {})) for c in claims]
    weights = [math.exp(s - max(scores)) for s in scores]
    total = sum(weights)
    return [w / total for w in weights]


def observe(model, values, target):
    label = 'target' if target else 'other'
    stats = model.setdefault(label, {})
    for feature, value in values.items():
        stat = stats.setdefault(feature, {'count': 0, 'sum': 0.})
        stat['count'] += 1
        stat['sum'] += value
