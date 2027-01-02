import unittest

from scripts.check_nature_website_coverage import ArticleLinks, direct_nature_feeds


class NatureWebsiteCoverageTests(unittest.TestCase):
    def test_extracts_dois_only_from_article_paths(self):
        parser = ArticleLinks()
        parser.feed('''
          <a href="/nmat/articles/10.1038/s41563-026-02855-5">paper</a>
          <a href="/nmat/articles/10.1038/s41563-026-02855-5?utm_source=rss">duplicate</a>
          <a href="/subjects/energy">not a paper</a>
        ''')
        self.assertEqual(parser.links, {"10.1038/s41563-026-02855-5"})

    def test_nature_communications_subject_feeds_collapse_to_one_site_check(self):
        class FakePath:
            def read_text(self, encoding):
                return "\\n".join([
                    "https://www.nature.com/subjects/physical-sciences/ncomms.rss",
                    "https://www.nature.com/subjects/earth-and-environmental-sciences/ncomms.rss",
                    "https://www.nature.com/nmat.rss",
                ])
        feeds = direct_nature_feeds(FakePath())
        self.assertEqual([x[0] for x in feeds], ["ncomms", "nmat"])


if __name__ == "__main__":
    unittest.main()
