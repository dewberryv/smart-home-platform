"""Демонстрационный тест для лабораторной №5: показывает, как пайплайн реагирует на упавший тест.

Обычно пропускается. Падает намеренно, только если задана переменная CI_DEMO_FAIL=1
(в GitHub: Actions -> CI/CD -> Run workflow -> галочка «fail_demo»).
"""
import os
import unittest


@unittest.skipUnless(os.environ.get("CI_DEMO_FAIL") == "1",
                     "демонстрационный тест: включается переменной CI_DEMO_FAIL=1")
class PipelineFailureDemo(unittest.TestCase):
    def test_pipeline_stops_on_failed_test(self):
        self.fail("Намеренное падение для демонстрации: пайплайн должен остановиться, "
                  "а сборка образов, публикация и деплой не должны запуститься")


if __name__ == "__main__":
    unittest.main()
