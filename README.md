# oracle-grab

오라클 무료 ARM 서버(pj-server)를 PC 없이 자동으로 잡는 저장소.
GitHub Actions가 10분마다 `grab.py`를 실행한다.

- 서버 없음 → 1코어·6GB로 만들기 시도
- 서버 있음 → 4코어·24GB로 키우기 시도
- 4코어·24GB 완료 → 텔레그램 알림 후 워크플로 자동 꺼짐

비밀값(OCI_CONFIG, OCI_KEY, TG_TOKEN, TG_CHAT)은 저장소 Settings → Secrets에만 있고 코드에는 없다.
`ssh_public_key.pub`는 공개키라 공개돼도 괜찮다.
