import glob
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    files = sorted(glob.glob(str(ROOT / "dataset" / "*.sqlite")))
    print("SQLITE_FILES", len(files))
    for filename in files:
        connection = sqlite3.connect(filename)
        print("\nFILE", Path(filename).name)
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        for (table,) in tables:
            columns = list(connection.execute(
                "PRAGMA table_info([{}])".format(table)
            ))
            print("TABLE", table)
            print("SCHEMA", [(column[1], column[2]) for column in columns])
            print("ROWS", connection.execute(
                "SELECT COUNT(*) FROM [{}]".format(table)
            ).fetchone()[0])
            print("NULL_COUNTS", [
                (column[1], connection.execute(
                    "SELECT COUNT(*) FROM [{}] WHERE [{}] IS NULL".format(
                        table, column[1]
                    )
                ).fetchone()[0])
                for column in columns
            ])
        connection.close()


if __name__ == "__main__":
    main()
