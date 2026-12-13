"""Leitura das datas das abas de gira e de retorno."""

from datetime import date, datetime

from app.importacao_giras import data_da_aba, ler_data


def test_data_da_aba():
    assert data_da_aba("11122026") == date(2026, 12, 11)
    assert data_da_aba("290526") == date(2026, 5, 29)
    assert data_da_aba("1506") == date(2025, 6, 15)  # sem ano: 2025
    assert data_da_aba("2026") is None               # mês 26
    assert data_da_aba("copia de 07082026") is None
    assert data_da_aba("modelo") is None


def test_ler_data():
    assert ler_data(datetime(2026, 9, 18)) == date(2026, 9, 18)
    assert ler_data(27032026.0) == date(2026, 3, 27)  # data digitada como número
    assert ler_data("27032026.0") == date(2026, 3, 27)
    assert ler_data("0711/2025") == date(2025, 11, 7)
    assert ler_data("07/11/25") == date(2025, 11, 7)
    assert ler_data("-") is None
