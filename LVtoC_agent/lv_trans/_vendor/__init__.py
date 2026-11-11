"""Private parser sources maintained with LVtoC."""


def package_files(directory, prefix=""):
    """Yield the same stable resource names from a source tree or worker ZIP."""
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name == "__pycache__" or entry.name.endswith(".pyc"):
            continue
        name = prefix + entry.name
        if entry.is_dir():
            yield from package_files(entry, name + "/")
        elif entry.is_file():
            yield name, entry
