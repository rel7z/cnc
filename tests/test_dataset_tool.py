import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from dataset_tool import (
    DATASET_REGISTRY,
    get_dataset_info,
    normalize_domain_fast,
    ingest_dataset_stream,
    get_dataset_system_status,
)
from main import connect


class TestDatasetTool(unittest.TestCase):
    def test_dataset_registry_info(self):
        info = get_dataset_info("humbleworth/registered-domains")
        self.assertEqual(info["id"], "humbleworth/registered-domains")
        self.assertEqual(info["total_domains"], 255097510)
        self.assertEqual(info["expected_bytes"], 4310624710)
        self.assertIn("huggingface.co", info["hf_url"])

    def test_normalize_domain_fast(self):
        # Valid domain
        host, url = normalize_domain_fast("example.com\n")
        self.assertEqual(host, "example.com")
        self.assertEqual(url, "https://example.com/")

        # Clean subdomains / domains
        host, url = normalize_domain_fast("  My-Site123.Co.UK.  ")
        self.assertEqual(host, "my-site123.co.uk")
        self.assertEqual(url, "https://my-site123.co.uk/")

        # Invalid domains
        self.assertEqual(normalize_domain_fast(""), (None, None))
        self.assertEqual(normalize_domain_fast("no-dot-tld"), (None, None))
        self.assertEqual(normalize_domain_fast("spaces in domain.com"), (None, None))
        self.assertEqual(normalize_domain_fast("https://example.com/path"), (None, None))

    def test_ingest_dataset_stream(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            sample_file = tmp / "sample-domains.txt"
            sample_domains = [
                "alpha.com",
                "beta.org",
                "gamma.net",
                "invalid space domain.com",
                "delta.io",
                "alpha.com",  # duplicate
            ]
            sample_file.write_text("\n".join(sample_domains))

            db_path = tmp / "test-catalog.db"
            db = connect(db_path)
            db.close()

            status = ingest_dataset_stream(
                sample_file,
                db_path,
                source_label="test:humbleworth",
                batch_size=2,
            )

            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["accepted"], 5)  # 5 valid lines (including dup line)
            self.assertEqual(status["rejected"], 1)

            # Check database contents
            db = sqlite3.connect(db_path)
            sites = db.execute("SELECT count(*) FROM sites").fetchone()[0]
            self.assertEqual(sites, 4)  # 4 unique valid sites

            imp_row = db.execute("SELECT source, accepted, rejected FROM imports WHERE id = ?", (status["import_id"],)).fetchone()
            self.assertEqual(imp_row[0], "test:humbleworth")
            self.assertEqual(imp_row[1], 5)
            self.assertEqual(imp_row[2], 1)
            db.close()

    def test_get_dataset_system_status(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            datasets_dir = tmp / "datasets"
            datasets_dir.mkdir()
            db_path = tmp / "test.db"
            db = connect(db_path)
            db.close()

            # Place dummy file
            dummy_file = datasets_dir / "registered-domains.txt"
            dummy_file.write_text("test1.com\ntest2.com\n")

            status = get_dataset_system_status(datasets_dir, db_path)
            self.assertEqual(len(status["datasets"]), 1)
            ds = status["datasets"][0]
            self.assertEqual(ds["id"], "humbleworth/registered-domains")
            self.assertTrue(ds["file_present"])
            self.assertGreater(ds["file_bytes"], 0)
            self.assertFalse(ds["is_imported"])


if __name__ == "__main__":
    unittest.main()
