def test_disconnect_is_per_user_and_survives_new_tokens(connect):
    db = connect()

    def touch(user):
        return db.execute(
            "select id from touch_agent_connection('issuer',%s,'client','test',array['brands:read'])",
            (user,),
        ).fetchone()

    db.execute("insert into profiles(clerk_user_id) values ('one'),('two')")
    first = touch("one")
    assert first == touch("one")
    second = touch("two")
    db.execute("update agent_connections set revoked_at=now() where id=%s", first)
    assert touch("one") is None
    assert touch("two") == second
