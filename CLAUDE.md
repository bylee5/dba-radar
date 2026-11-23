# DBA Radar — 작업 규칙

- 코드를 바꿀 때는 항상 `tests/` 에 테스트를 추가·수정하고, 전체 테스트가 통과한 상태로 마무리한다.
  ```bash
  .venv/Scripts/python -m unittest discover -s tests -t . -v
  ```
- 테스트는 표준 `unittest` 만 사용한다 (추가 패키지 없음).
- 테스트에서 실제 AWS · 알리바바 · vCenter · DB 에 접속하지 않는다 — 가짜 응답(`tests/test_alicloud.py` 의 FakeAcct,
  `tests/test_vmware.py` 의 FakeApi 등)이나 데모 모드를 쓴다.
- 화면 테스트는 임시 폴더에서 실행해 실제 `data/`(이력 DB · 접속 검사 결과)에 쓰지 않는다 (`tests/test_app.py` 참고).
- 비밀값(키 · 비밀번호)은 환경변수로만 다루고 `config.yaml` · 코드 · 테스트에 넣지 않는다.
