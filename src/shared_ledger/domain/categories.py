"""Built-in ledger category codes and display labels."""

CATEGORY_CODES = {
    "EXPENSE": (
        ("EXPENSE_FOOD", "餐饮"),
        ("EXPENSE_TRANSPORT", "交通"),
        ("EXPENSE_SHOPPING", "购物"),
        ("EXPENSE_HOUSING", "居住"),
        ("EXPENSE_UTILITIES", "水电"),
        ("EXPENSE_ENTERTAINMENT", "娱乐"),
        ("EXPENSE_OTHER", "其他"),
    ),
    "INCOME": (
        ("INCOME_SALARY", "工资"),
        ("INCOME_BONUS", "奖金"),
        ("INCOME_OTHER", "其他"),
    ),
}

CATEGORY_LABELS = {
    entry_type: dict(entries) for entry_type, entries in CATEGORY_CODES.items()
}
