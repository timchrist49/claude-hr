def page(items, number, size):
    """Return one 1-based page and whether another item exists."""
    if number < 1 or size < 1:
        raise ValueError("number and size must be positive")
    start = (number - 1) * size
    end = start + size
    return list(items[start:end]), end <= len(items)
