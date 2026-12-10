from fbwatcher.matcher import Matcher, strip_accents


def test_strip_accents_handles_vietnamese():
    assert strip_accents("Đường giá rẻ") == "Duong gia re"


def test_unaccented_keyword_matches_any_accents():
    m = Matcher(["gia re"])
    assert m.match("Nhà GIÁ RẺ quận 7") == ["gia re"]
    assert m.match("nha gia re") == ["gia re"]


def test_accented_keyword_matches_exact_or_unaccented_only():
    m = Matcher(["bán"])
    assert m.match("Cần bán xe") == ["bán"]
    assert m.match("can ban xe") == ["bán"]
    assert m.match("bạn ơi") == []


def test_whole_words_only():
    m = Matcher(["thuê"])
    assert m.match("cho thuê phòng") == ["thuê"]
    assert m.match("thuêbao") == []


def test_multi_word_keyword_tolerates_extra_whitespace():
    assert Matcher(["cho thuê"]).match("cho \n  thuê căn hộ") == ["cho thuê"]


def test_regex_keyword():
    m = Matcher([r"re:\d+\s*(tr|triệu)\b"])
    assert m.match("Giá 5 triệu/tháng") == [r"re:\d+\s*(tr|triệu)\b"]
    assert m.match("giá thương lượng") == []


def test_exclude_wins():
    m = Matcher(["bán"], exclude=["đã bán"])
    assert m.match("Đã bán, cảm ơn mọi người") == []
    assert m.match("Cần bán gấp") == ["bán"]


def test_empty_text():
    assert Matcher(["x"]).match("") == []
