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

실제 팟캐스트 생성에는 AI Worker가 필요합니다. AI 저장소는 기본적으로 `../ai`에 두고, 참조 음성 `anchor.wav`와 `reporter.wav`는 `storage/ai/refs/`에 둡니다. 경로를 바꾸려면 `.env`의 `AI_SOURCE_DIR`과 `AI_ASSETS_DIR`을 설정합니다.

사용하는 모델의 API 키를 `.env`에 설정합니다. 별도 Worker 설정 파일을 `storage/ai/worker.yaml`에 두었다면 `AX_CONFIG=/app/ai/worker.yaml`을 추가합니다.

```bash
docker compose --profile ai up --build -d worker
```

## API

| 기능 | 엔드포인트 |
| --- | --- |
| 생성 요청 | `POST /api/podcasts/` |
| 상태 조회 | `GET /api/podcasts/{run_id}/status/` |
| MP3 다운로드 | `GET /api/podcasts/{run_id}/download/` |

생성 요청에는 배포 날짜와 기사 1~5개를 보냅니다. 응답의 `run_id`로 상태를 조회하면 생성 완료 후 다운로드 경로를 받을 수 있습니다. MP3는 완료 후 1시간 동안 다운로드할 수 있습니다.

## 종료

```bash
docker compose --profile ai down
```
