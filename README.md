## 로컬 실행

Docker Desktop을 켜고 `backend` 폴더에서 실행합니다.

```bash
test -f .env || cp .env.example .env
```

`.env`에 `DJANGO_SECRET_KEY`, `DB_PASSWORD`, `MYSQL_ROOT_PASSWORD`를 설정합니다. 프런트엔드가 Django에 직접 요청한다면 `CORS_ALLOWED_ORIGINS`에 프런트엔드 주소를 추가합니다.

```bash
docker compose up --build -d --wait
docker compose exec backend python src/manage.py migrate
```

[Swagger UI](http://127.0.0.1:8000/api/docs/)에서 API를 호출할 수 있습니다.

## AI Worker

AI 저장소는 기본적으로 `../ai`에 둡니다. AI 담당자가 제공한 전체 Worker 설정을 `storage/ai/worker.yaml`에 두고, `tts.backend`가 `modal`인지 확인합니다. `tts.voices.ANNOUNCER`에 참조 WAV 경로를, `tts.ref_texts.ANNOUNCER`에 그 음성의 전체 전사를 지정합니다. 자료 경로를 바꾸려면 `.env`의 `AI_SOURCE_DIR`과 `AI_ASSETS_DIR`을 설정합니다.

`.env`에 사용할 모델의 API 키와 `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`을 설정합니다. 컨테이너 내 기본 설정 경로는 `/app/ai/worker.yaml`이며, 다른 파일을 사용하면 `AX_CONFIG`에 해당 경로를 지정합니다.

```bash
docker compose --profile ai up --build -d worker
```

## API

프런트엔드를 `VITE_PODCAST_API_BASE_URL=/`로 실행하면 로그인 없이 제작 화면을 사용할 수 있습니다. 브라우저 쿠키를 기준으로 작업을 생성한 세션에서만 상태와 결과를 조회할 수 있습니다.

| 기능 | 엔드포인트 |
| --- | --- |
| 생성 요청용 CSRF 토큰 발급 | `GET /api/podcasts/session/` |
| 생성 요청 | `POST /api/podcasts/` |
| 상태 조회 | `GET /api/podcasts/{run_id}/status/` |
| MP3 다운로드 | `GET /api/podcasts/{run_id}/download/` |
| 대본 TXT 다운로드 | `GET /api/podcasts/{run_id}/script/` |
| 재생 화면 문장별 대본 조회 | `GET /api/podcasts/{run_id}/transcript/` |

생성 요청에는 배포 날짜와 기사 1~5개를 보냅니다. API를 직접 호출할 때는 먼저 발급받은 토큰을 `X-CSRFToken` 헤더에 넣고 발급 응답의 쿠키를 함께 보냅니다. 생성 응답에서 받은 세션 쿠키를 이어서 사용하며, 상태 조회 응답에서 다운로드 경로를 확인할 수 있습니다. 오디오와 대본은 완료 후 1시간 동안 이용할 수 있습니다.

## 종료

```bash
docker compose --profile ai down
```
