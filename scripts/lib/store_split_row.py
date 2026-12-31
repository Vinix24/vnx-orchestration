"""The ``store:split`` row: a failure in it, its import too, is a ``WARN`` and ends nothing."""
def check_store_split(project_dir):
    try:
        from store_split import check_store_split as measure
        return measure(project_dir)
    except Exception as exc:  # vnx-silent-except: surfaced as WARN, never as PASS
        return "WARN", f"could not measure whether the store is split: {exc}"
