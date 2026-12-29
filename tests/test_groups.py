import random
import pytest
from forgeguard.groups import _feature, group_files

def _changes(*paths):
    return [{"new_path": p, "diff": f"+{p}"} for p in paths]

def _paths(groups):
    return [[c["new_path"] for c in g] for g in groups]

ORDERS = [f"src/main/java/shop/Order{i}Controller.java" for i in range(8)]
USERS = ["src/main/java/shop/UserController.java", "src/main/java/shop/UserService.java",
         "src/main/java/shop/impl/UserServiceImpl.java", "src/main/resources/mapper/UserMapper.xml",
         "src/test/java/shop/UserServiceTest.java"]
BUTTONS = ["ui/button.tsx", "ui/button.test.tsx", "ui/button.module.css"]

def _together(files, others):
    mixed = files + others
    random.Random(3).shuffle(mixed)
    return any(set(files) <= set(g) for g in _paths(group_files(_changes(*mixed))))

def test_ten_files_stay_one_group_in_their_order():
    changes = _changes(*[f"{i}.py" for i in (3, 1, 2, 9, 8, 7, 6, 5, 4, 0)])
    assert group_files(changes) == [changes] and group_files(changes[:1]) == [changes[:1]]

def test_layers_of_one_feature_land_together():
    assert _together(USERS, ORDERS)

def test_component_its_test_and_its_styles_land_together():
    assert _together(BUTTONS, [f"ui/{c}{i}.tsx" for c in "az" for i in range(4)])

def test_forty_unrelated_files_give_four_groups_of_ten():
    assert [len(g) for g in group_files(_changes(*[f"src/a{i}.py" for i in range(1, 41)]))] == [10] * 4

def test_same_name_in_another_module_is_another_feature():
    split = _paths(group_files(_changes(*[f"{m}/x/User{e}.java" for m in ("a", "b") for e in (
        "Controller", "Service", "Mapper", "Dao", "DTO", "VO")])))
    assert [{p[0] for p in g} for g in split] == [{"a"}, {"b"}]

@pytest.mark.parametrize("path, feature", [
    ("src/user/UserServiceImplTest.java", ("src", "user")), ("ui/Button.stories.tsx", ("ui", "button")),
    ("types/api.d.ts", ("types", "api")), ("README.md", ("", "readme")),
    ("src/Test.java", ("src", "test")), ("src/ServiceTest.java", ("src", "service"))])     # never empty
def test_feature_is_the_top_folder_and_the_name_without_endings(path, feature):
    assert _feature({"new_path": path}) == feature

def test_every_file_is_in_exactly_one_group_of_at_most_ten():
    rng = random.Random(5)
    for _ in range(300):
        paths = {f"{rng.choice('abc')}/{rng.choice(['User', 'Order', 'x'])}{rng.choice(['Service', 'Impl', 'Test', ''])}"
                 f"{rng.randrange(9)}.{rng.choice(['java', 'xml', 'test.ts'])}" for _ in range(rng.randrange(1, 70))}
        paths |= {f"m/d{i}/Big.java" for i in range(rng.choice([0, 0, 25]))}
        changes = _changes(*sorted(paths))
        groups = group_files(changes)
        assert sorted(p for g in _paths(groups) for p in g) == sorted(paths)
        assert all(0 < len(g) <= 10 for g in groups)
        if len(changes) > 10:                        # whatever the order they come in
            assert groups == group_files(rng.sample(changes, len(changes)))

@pytest.mark.parametrize("count, sizes", [
    (100, [10] * 10), (120, [10] * 12), (121, [11] * 11), (300, [25] * 12), (1000, [84] * 11 + [76])])
def test_twelve_groups_are_enough_for_any_number_of_files(count, sizes):
    groups = group_files(_changes(*[f"src/a{i:04}.py" for i in range(count)]))
    assert [len(g) for g in groups] == sizes

def test_features_stay_whole_when_the_groups_get_larger():
    paths = [f"src/{layer}/Name{i:02}{layer}.java" for i in range(40)
             for layer in ("Controller", "Service", "ServiceImpl", "Mapper", "Dao", "DTO")]
    groups = _paths(group_files(_changes(*paths)))
    assert len(groups) <= 12 and sorted(p for g in groups for p in g) == sorted(paths)
    homes = [{n for n, g in enumerate(groups) if any(f"/Name{i:02}" in p for p in g)} for i in range(40)]
    assert all(len(home) == 1 for home in homes)
