from tklr.tklr_env import PriorityConfig


def test_priority_config_defaults_to_first_through_fifth():
    cfg = PriorityConfig.model_validate(None)
    # Defaults documented in README 2.13 (p1=16, p2=10, p3=4, p4=0, p5=-2).
    assert cfg.root == {
        "first": 16.0,
        "second": 10.0,
        "third": 4.0,
        "fourth": 0.0,
        "fifth": -2.0,
    }


def test_priority_config_migrates_legacy_names():
    cfg = PriorityConfig.model_validate(
        {
            "next": 9,
            "high": 7,
            "medium": 4,
            "low": 1,
            "someday": -4,
        }
    )
    assert cfg.root == {
        "first": 9.0,
        "second": 7.0,
        "third": 4.0,
        "fourth": 1.0,
        "fifth": -4.0,
    }


def test_priority_config_migrates_numeric_names():
    cfg = PriorityConfig.model_validate({"1": 11, "3": 6, "5": -6})
    assert cfg.root == {
        "first": 11.0,
        "second": 10.0,
        "third": 6.0,
        "fourth": 0.0,
        "fifth": -6.0,
    }

