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

## 운영 구성

Vercel은 React 화면을 제공하고 `/api/*`를 EC2의 HTTPS 주소로 전달합니다. EC2에서는 네 컨테이너가 Compose의 내부 네트워크를 사용합니다.

| 컨테이너 | 역할 |
| --- | --- |
| Nginx | 80과 443을 수신합니다. HTTPS 리디렉션, TLS, 요청 제한, Django API·Admin 전달, Admin 정적 파일 제공을 담당합니다. |
| Django + Gunicorn | 요청 등록·상태 조회·결과 제공과 Django Admin을 담당합니다. Nginx에서만 연결합니다. |
| AI Worker | MySQL 대기열을 읽고 기존 AI 패키지 CLI를 실행합니다. Modal 원격 TTS를 사용하고 S3 게시를 마친 후 작업을 완료 처리합니다. |
| MySQL 8.4 | 작업 상태와 관리자·세션·감사 기록을 보관합니다. 포트는 Compose 내부에서 사용합니다. |

`podcast_storage`는 Django와 Worker가 공유하는 입력·중간 파일 볼륨입니다. `ai_model_cache`와 `mysql_data`는 별도의 영속 볼륨입니다. EC2의 Docker 데이터 경로를 암호화된 EBS에 두고, 재부팅 시 EBS가 Docker보다 먼저 마운트되도록 설정합니다. 기존 운영 데이터를 이전할 때 MySQL 백업과 공유 볼륨을 함께 확인하세요.

### S3와 접근 정책

운영에서는 `PODCAST_RESULT_STORAGE=s3`를 사용합니다. 로컬 개발 기본값은 `local`입니다. 게시된 작업은 DB에 기록된 저장소 종류로 계속 조회됩니다. 기존 로컬 작업은 원래 공유 볼륨의 파일을 조회합니다.

운영 시작 후 버킷이나 접두사를 변경할 때는 보관 중인 객체도 함께 이전합니다.

| S3 기본 경로 | 내용 |
| --- | --- |
| `results/<run_id>/inputs/<source_id>.txt` | 기사 제목, 발행 날짜와 원문 |
| `results/<run_id>/manifest.json` | 작업 정보와 입력 파일 연결 |
| `results/<run_id>/podcast.mp3` | 작업당 하나의 최종 MP3 |
| `results/<run_id>/episode_merged.json` | 최종 대본 |
| `results/<run_id>/timeline.json` | 문장별 재생 시간 |

Worker는 위 파일을 모두 확인하고 업로드가 끝난 뒤 성공으로 기록합니다. 업로드에 실패하면 같은 객체 키로 재시도합니다. AI 렌더링을 끝낸 작업은 게시 단계부터 재개합니다. 정리 명령은 게시 완료 후 EBS의 작업 복사본을 지웁니다. TXT는 대본 JSON에서 요청 시 생성합니다.

- 일반 사용자에게는 작업을 만든 브라우저 세션과 완료 후 1시간이 필요합니다. 만료된 결과 API는 `410 Gone`을 반환합니다.
- 권한을 가진 운영자는 작업 완료 후 30일 동안 Admin에서 결과물을 조회할 수 있습니다. 실패 작업의 잔여 파일은 다음 정리에서 제거합니다.
- 운영자는 삭제 권한이 있으면 결과를 일찍 삭제할 수 있습니다. 조회·삭제 시도는 사용자, 작업 ID, 시각, 결과가 포함된 감사 로그에 기록됩니다.
- Django가 인증을 확인하고 비공개 S3에서 직접 스트리밍합니다. MP3는 `Range`를 지원하며 결과 응답은 캐시하지 않습니다. Presigned URL은 Django의 전송 부하를 줄일 수 있지만 URL을 가진 사람이 유효기간 내에 접근할 수 있으므로 현재 브라우저 세션 정책에는 Django 프록시가 적합합니다.
- 파일 삭제가 끝나면 기사 메타데이터와 브라우저 세션 연결을 제거합니다. 콘텐츠를 지운 작업 기록을 완료 시각 기준 90일, 감사 로그를 기록 시각 기준 90일 보관하는 기본값을 제안합니다. 운영팀이 승인한 기간을 `PODCAST_DB_RETENTION_DAYS`로 설정하세요. 30일 결과 정책 때문에 최소값은 30일입니다.
- S3 Lifecycle 예시는 인스턴스가 꺼져 있어도 작동하는 31일 보조 정책입니다. S3는 객체 생성 시각을 기준으로 계산하며 실제 삭제는 비동기입니다. 애플리케이션은 완료 시각을 기준으로 30일에 접근을 차단하고 정리 명령이 실제 삭제를 처리합니다. [S3 Lifecycle 공식 문서](https://docs.aws.amazon.com/AmazonS3/latest/userguide/intro-lifecycle-rules.html)

### AWS 및 인증서 준비

1. EC2에 Docker Engine과 Compose, Certbot을 준비합니다. Elastic IP를 연결하고 API 도메인의 DNS A 레코드를 해당 주소로 지정합니다. Security Group에는 API용 80과 443을 허용합니다. GitHub Actions는 Session Manager에서 SSH 터널을 열기 때문에 배포 러너용 인바운드 22 규칙이 필요 없습니다.
2. 버킷은 전용으로 만들고 Block Public Access와 기본 암호화(SSE-S3)를 활성화합니다. 결과물의 물리적 삭제를 위해 버전 관리와 Object Lock을 끈 버킷을 사용합니다. `deploy/aws/s3-lifecycle.example.json`에 있는 규칙을 같은 접두사로 설정합니다.
3. `deploy/aws/ec2-artifact-policy.example.json`의 버킷과 접두사를 맞춰 EC2 인스턴스 프로파일의 IAM Role에 연결합니다. 인스턴스는 IMDSv2만 허용하고 Docker에서 접근할 수 있도록 응답 hop limit을 2로 설정합니다. boto3는 EC2의 임시 자격 증명을 사용합니다. [EC2 메타데이터 옵션](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-options.html)
4. 첫 인증서는 Nginx를 띄우기 전에 DNS와 80 포트를 확인하고 발급합니다. 예를 들어 운영 API 주소를 `API_DOMAIN`에 지정한 후 `sudo certbot certonly --standalone -d "$API_DOMAIN"`을 실행합니다. 인증서 디렉터리와 ACME 웹루트 폴더를 호스트에 준비하고 `.env.prod`의 경로를 채웁니다. 컨테이너의 TLS 경로는 마운트된 디렉터리 기준으로 지정합니다. 갱신에는 실행 중인 Nginx가 제공하는 `/.well-known/acme-challenge/`와 연결된 호스트 웹루트를 사용하도록 `certbot reconfigure --cert-name "$API_DOMAIN" --webroot --webroot-path "$ACME_DIR"`로 전환합니다. Certbot의 deploy hook에 운영 릴리스의 Compose `exec -T nginx nginx -s reload`를 연결합니다. [Certbot 공식 문서](https://eff-certbot.readthedocs.io/en/stable/using.html)

### 배포 환경변수

호스트에만 `.env.prod.example`을 복사해 `.env.prod`를 만들고 접근 권한을 제한합니다. 배포 후에도 값은 서버의 파일에서 관리합니다.

| 항목 | 설정 |
| --- | --- |
| Django | `DJANGO_SECRET_KEY`는 운영 비밀값, `DJANGO_ALLOWED_HOSTS`는 API 호스트입니다. `CORS_ALLOWED_ORIGINS`와 `CSRF_TRUSTED_ORIGINS`에는 Vercel의 실제 HTTPS 출처를 지정합니다. Compose의 운영 설정은 DEBUG를 끕니다. |
| DB | `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `MYSQL_ROOT_PASSWORD`를 설정합니다. 연결 호스트는 내부 서비스 `mysql`입니다. |
| S3 | `AWS_DEFAULT_REGION`, `PODCAST_S3_BUCKET`, `PODCAST_S3_PREFIX`, `PODCAST_RESULT_STORAGE`를 설정합니다. |
| Worker | `AI_ASSETS_DIR`은 호스트의 절대 경로입니다. `worker.yaml`과 참조 WAV를 두고 컨테이너의 `AX_CONFIG`를 맞춥니다. 해당 모델의 `GEMINI_API_KEY`와 `ANTHROPIC_API_KEY`, `MODAL_TOKEN_ID`와 `MODAL_TOKEN_SECRET`을 설정합니다. 컨테이너 UID 10001에 필요한 파일 읽기 권한을 부여합니다. |
| 제한·타임아웃 | 기본값은 브라우저당 시간당 3건, 전체 시간당 20건, 대기·실행 합계 10건, Worker 동시 실행 1건입니다. 요청은 512 KiB, 기사 제목은 300자, 본문은 기사당 5만 자 및 총 128 KiB까지 허용합니다. AI 실행은 기본 900초 및 최대 2회, S3 게시 시도는 최대 3회입니다. 독립 AI 제공자에도 예산·할당량을 설정합니다. |
| TLS·이미지 | `PODCAST_NGINX_SERVER_NAME`, `PODCAST_TLS_DIR`, `PODCAST_ACME_DIR`, `PODCAST_NGINX_TLS_CERT`, `PODCAST_NGINX_TLS_KEY`를 설정합니다. 릴리스의 `images.env`가 `PODCAST_API_IMAGE`와 `PODCAST_WORKER_IMAGE`를 지정합니다. |

Nginx는 IP별 요청 제한을 적용합니다. Vercel을 통해 전달된 요청의 IP 제한은 연결 출발지에 적용됩니다. Django는 MySQL을 기준으로 모든 프로세스에 동일하게 전체 한도와 세션별 한도를 적용합니다. 같은 세션에서 동일한 내용의 실행 중 작업이나 유효한 완료 결과를 다시 요청하면 기존 작업 ID를 돌려줍니다.

### 배포와 롤백

서버에 동일한 Compose 프로젝트 이름을 사용합니다. `deploy/release.sh`는 버전이 붙은 API·Worker 이미지를 받아 MySQL 준비, 마이그레이션, `collectstatic`, 서비스 기동, HTTPS Health Check를 수행합니다. 첫 릴리스 이후에는 이전 정상 릴리스의 앱 이미지로 복원할 수 있습니다. DB 마이그레이션은 복원 시 그대로 유지되므로 릴리스는 이전 이미지와 호환되는 순서로 설계하고, DB 복원이 필요한 경우 해당 백업을 별도로 적용합니다.

서버에서 운영 Compose를 직접 실행하거나 관리 명령을 실행할 때는 아래와 같은 방식으로 동일한 환경 파일과 릴리스 파일을 지정합니다. 작업 내용의 경로에는 실제 서버 경로를 사용합니다.

```bash
compose=(docker compose --env-file "$DEPLOY_ROOT/.env.prod" --env-file "$RELEASE_DIR/images.env" -f "$RELEASE_DIR/docker-compose.prod.yml")
"${compose[@]}" config --quiet
"${compose[@]}" exec -T backend python src/manage.py check --deploy
"${compose[@]}" exec backend python src/manage.py createsuperuser
```

운영자는 HTTPS API 주소의 `/admin/`에 로그인합니다. 읽기 그룹에는 `pipeline.view_job`, `podcasts.view_episode`를, 삭제 담당자에게는 추가로 `pipeline.purge_job_artifacts`를 부여합니다. 감사 로그는 `pipeline.view_artifactaudit` 권한으로 조회합니다. 작업 목록에서 생성 날짜·상태·저장 상태로 필터링하거나 작업·에피소드 ID로 검색할 수 있습니다.

### 정리 명령 예약

`cleanup_podcasts --dry-run`은 대상 작업을 출력합니다. 실제 실행은 완료된 작업의 중간 파일을 정리하고, 실패 잔여물과 기한이 지난 S3 객체, 보관 기간이 지난 DB 기록을 처리합니다. 삭제 실패는 다음 실행에 같은 작업부터 다시 처리할 수 있습니다. 다음 명령을 호스트의 cron 또는 systemd timer에서 10분마다 실행할 수 있습니다. Docker 실행 권한을 가진 전용 계정의 스케줄에 등록합니다.

```bash
"${compose[@]}" exec -T backend python src/manage.py cleanup_podcasts --dry-run
"${compose[@]}" exec -T backend python src/manage.py cleanup_podcasts
"${compose[@]}" exec -T backend python src/manage.py clearsessions
```

정기 실행 예시는 다음과 같습니다. `/opt/podcast`를 실제 배포 루트로 바꿉니다. `deploy/cleanup.sh`는 현재 릴리스를 읽어 실제 정리와 만료된 세션 정리를 실행합니다.

```cron
*/10 * * * * root_dir=/opt/podcast; release=$(cat "$root_dir/current-release") && /bin/bash "$release/deploy/cleanup.sh" "$root_dir"
```

### GitHub Actions

PR과 `develop` 대상 CI에서 API 이미지 빌드, 임시 MySQL 테스트와 운영 설정 검사를 수행합니다. 운영 배포는 GitHub 기본 브랜치에 워크플로우가 등록된 상태에서 `main`을 선택해 수동 실행합니다. GitHub의 `production` Environment에도 배포 브랜치를 `main`으로 제한하고, 가능한 경우 승인자를 지정합니다.

#### AWS OIDC와 SSM 준비

1. IAM의 `token.actions.githubusercontent.com` OIDC 공급자에 `sts.amazonaws.com` audience가 있는지 확인합니다. `showcase-github-deploy-role`의 신뢰 관계에 [OIDC 신뢰 정책 예시](deploy/aws/github-deploy-oidc-trust.example.json)를 적용합니다. 저장소와 소유자의 ID, `main`의 전체 ref, `production` 환경과 워크플로우 이름을 검사합니다. 두 `sub` 값은 GitHub의 기존 및 불변 주체 형식을 지원합니다. 실제 레포에 별도 주체 템플릿이 설정되어 있다면 정확한 주체 값으로 맞춥니다. [GitHub OIDC 주체 형식](https://docs.github.com/en/actions/reference/security/oidc#immutable-subject-claims) · [AWS OIDC 조건 키](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html)
2. `showcase-github-deploy-policy`를 [SSM SSH 권한 예시](deploy/aws/github-deploy-ssm-policy.example.json)와 대조하고 이 역할에 적용합니다. 지정한 EC2와 AWS 소유 `AWS-StartSSHSession` 문서로만 세션을 시작하도록 범위를 제한합니다. 데이터 채널과 종료 권한은 해당 인스턴스에서 그 호출자가 시작한 세션으로 한정합니다. 역할에 다른 광범위한 SSM 허용 정책이 연결되어 있는지도 확인합니다. `sts get-caller-identity`는 IAM에서 추가 허용 권한을 부여하지 않아도 호출할 수 있습니다.
3. 자신의 세션을 찾는 데 IAM 사용자 이름 대신 `${aws:userid}`를 씁니다. IAM 사용자의 값은 사용자 고유 ID이고, OIDC 임시 역할 세션의 값은 `역할 고유 ID:역할 세션 이름`입니다. SSM이 세션에 설정하는 소유자 태그가 이 값과 일치합니다. 역할 세션 이름은 실행 ID와 시도 번호를 포함합니다. [SSM 세션 소유자 태그](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-examples.html) · [STS 호출자 확인](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html)
4. Systems Manager에서 EC2가 온라인 관리 노드인지 확인합니다. EC2에는 SSM Agent와 인스턴스 Role의 `AmazonSSMManagedInstanceCore`, 리전 SSM 서비스로의 아웃바운드 HTTPS가 필요합니다. SSH 데몬은 인스턴스 내부 22번에서 동작해야 하고 `ubuntu` 사용자의 `authorized_keys`에 기존 배포 키가 있어야 합니다. 인스턴스 Role은 배포용 GitHub OIDC Role과 별개입니다. Security Group에는 공개 SSH 규칙을 두지 않습니다. [Session Manager를 통한 SSH](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-getting-started-enable-ssh-connections.html)

#### GitHub 변수와 Secrets

| 추가 Repository Variable | 값 |
| --- | --- |
| `PODCAST_AWS_ROLE_ARN` | `arn:aws:iam::021891605425:role/showcase-github-deploy-role` |
| `PODCAST_AWS_REGION` | `ap-northeast-2` |
| `PODCAST_EC2_INSTANCE_ID` | `i-0f37d9edbc72de38f` |

- 기존 Repository 변수 `PODCAST_PRODUCTION_BRANCH=main`, `PODCAST_EC2_ROOT=/opt/podcast`, `PODCAST_AI_REPOSITORY`, `PODCAST_AI_REVISION`과 `PODCAST_DOCKER_PLATFORM`을 사용합니다. AI 리비전은 승인한 40자리 Git SHA입니다. `PODCAST_DEPLOY_RUNNER`는 별도 Linux 러너가 필요할 때 지정합니다. ARM 이미지는 해당 아키텍처의 러너에서 빌드할 수 있습니다.
- 기존 `PODCAST_EC2_USER=ubuntu`, `PODCAST_EC2_SSH_KEY`, `PODCAST_EC2_KNOWN_HOSTS`를 재사용합니다. `PODCAST_EC2_HOST=54.116.147.146`은 신뢰한 SSH 호스트 키의 `HostKeyAlias`입니다. 실제 SSM 연결 대상은 EC2 인스턴스 ID입니다. `known_hosts`의 키는 EC2에서 확인한 공개키와 일치해야 합니다. 비공개 AI 레포에는 기존 `PODCAST_AI_READ_TOKEN`을 사용합니다. 런타임 AI 키와 DB 비밀번호는 EC2에서 관리합니다.
- 새 Secret은 필요하지 않습니다. 워크플로우가 GitHub OIDC로 AWS 임시 자격 증명을 발급받습니다.

#### 첫 실행

1. IAM 정책과 GitHub 설정을 확인한 후 워크플로우 파일을 `main`에 반영합니다. GitHub Actions에서 **Deploy backend to EC2**를 열고 브랜치를 `main`으로 선택해 수동 실행합니다.
2. Runner는 필요한 경우 AWS CLI v2와 Session Manager Plugin을 공식 배포처에서 설치합니다. STS 호출자와 SSM을 경유한 SSH 인증·호스트 키 확인을 통과해야 릴리스 파일을 전송합니다. 파일 전송과 `release.sh` 호출은 동일한 SSH 설정을 사용합니다.
3. 배포 후 `https://ax-podcast.duckdns.org/healthz/`와 GitHub 배포 결과를 확인합니다. 이후 운영 요청을 확인하거나 실패 시 롤백 로그를 살펴봅니다.

### 백업, 복구, 운영 종료

작업 기록을 복원할 수 있도록 배포 전과 정기적으로 MySQL 백업을 확보합니다. 예시는 서버 폴더의 접근 권한 제한을 전제로 합니다.

```bash
umask 077
"${compose[@]}" exec -T mysql sh -ec 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction --set-gtid-purged=OFF "$MYSQL_DATABASE"' > "$BACKUP_FILE"
"${compose[@]}" exec -T mysql sh -ec 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot "$MYSQL_DATABASE"' < "$BACKUP_FILE"
```

복원 전에 파일을 검사하고 Django와 Worker 쓰기를 중지합니다. 백업 및 EBS 스냅샷에도 사용자 콘텐츠가 포함될 수 있으므로 접근과 삭제 기한을 운영 정책에 맞춥니다. DB 백업만으로 S3 결과물은 복원되지 않습니다.

운영을 종료할 때는 배포·정리 예약을 끄고, 보관해야 할 데이터와 기한을 확인한 뒤 컨테이너를 내립니다. 승인한 시점에 전용 S3 객체·버킷, EBS와 스냅샷, EC2 및 Elastic IP, DNS와 IAM 연결, 외부 API 자격 증명을 정리합니다.

### Vercel 연결

Production 빌드의 `VITE_PODCAST_API_BASE_URL=/`을 지정합니다. Vercel rewrite에서 `/api/:path*`를 EC2 API 주소의 `/api/:path*`에 연결하고, 뒤에 SPA 화면용 fallback을 둡니다. API rewrite 캐시는 끕니다. 현재 React 플레이어는 MP3를 내려받아 브라우저에서 재생합니다. 네이티브 Range 스트리밍으로 변경하려는 경우에만 플레이어 `src`를 같은 출처의 다운로드 경로로 연결하는 변경이 필요합니다.
