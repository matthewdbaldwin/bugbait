def clamp(x, lo, hi):
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def total(price, qty):
    cost = price * qty
    if qty >= 10:
        cost = cost * 0.9
    return round(cost, 2)


def gap(a, b):
    return a + b
