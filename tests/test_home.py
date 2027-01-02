from tests.conftest import FX, Client, Login


async def test_home_identifies_the_group_on_both_day_and_week(client: Client, login: Login):
    token = await login(FX.user_quispe)
    monday = (await client.do(token, "GET", "/api/v1/home?date=2026-05-18")).json()
    tuesday = (await client.do(token, "GET", "/api/v1/home?date=2026-05-19")).json()
    session = monday["today"][0]
    assert session["subject"] == "Matemática"
    assert session["grade"] == "5to"
    assert session["section"] == "B"
    assert tuesday["week"][0]["sessions"][0] == session


async def test_dashboard_identifies_the_same_group_as_home(client: Client, login: Login):
    token = await login(FX.user_quispe)
    home = (await client.do(token, "GET", "/api/v1/home?date=2026-05-18")).json()
    path = f"/api/v1/classes/{FX.class_mat_5b}/dashboard?term_id={FX.term_ii}&date=2026-05-18"
    dashboard = (await client.do(token, "GET", path)).json()
    for key in ("subject", "grade", "section"):
        assert dashboard[key] == home["today"][0][key]
