import pytest

from seed_chain.arithmetic import ArithmeticError_, evaluate, matches_claim


@pytest.mark.parametrize(
    ("expr", "value"),
    [
        ("2+3*4", 14),
        ("(2+3)*4", 20),
        ("2**10", 1024),
        ("1200 * 2", 2400),
        ("-3+5", 2),
        ("7 / 2 - (-1)", 4.5),
        ("120 * 0.15", 18),
        ("+2 ** -1", 0.5),
    ],
)
def test_values(expr, value):
    assert evaluate(expr) == pytest.approx(value)


@pytest.mark.parametrize(
    "expr",
    [
        "x+1",
        "(1).real",
        "__import__('os')",
        "open('f')",
        "pow(2, 3)",
        "lambda: 1",
        "2**1000",
        "2**2**2**2**2",
        "99**99",
        "1/0",
        "1%0",
        "(-8)**0.5",
        "sqrt(-1)",
        "True+1",
        "'a'*3",
        "1" * 301,
        "",
        "2^10",
        "1,200*2",
        "7//2",
        "7%2",
        "sqrt(16)",
        "abs(-1)",
        "min(5,100)",
        "1e5",
        "5 km",
        "$5",
    ],
)
def test_rejects(expr):
    with pytest.raises(ArithmeticError_):
        evaluate(expr)


@pytest.mark.parametrize(
    ("value", "text", "ok"),
    [
        (18.0, "15% of 120 is 18.", True),
        (21.0, "Three batches of 7 units give 22 units.", False),
        (3.14159, "Pi is about 3.14.", True),
        (3.16, "Pi is about 3.14.", False),
        (18.4, "Roughly 18 units.", True),
        (0.15, "The rate is 15%.", True),
        (1200.0, "We need 1,200 units.", True),
        (1200.0000001, "We need 1200 units.", True),
    ],
)
def test_matches_claim(value, text, ok):
    assert matches_claim(value, text) is ok
