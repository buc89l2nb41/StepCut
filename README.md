# StepCut

로컬 프로젝트를 정해진 시나리오대로 직접 조작하면서 녹화하고, 조작 로그를 기준으로 30~60초 데모 영상을 자동으로 편집하는 도구입니다.
녹화·편집은 MCP 도구로만 이루어지고, 에이전트(Cursor agent CLI 또는 Claude Code)가 그 도구를 불러 영상 한 편을 끝까지 만듭니다. 사람은 시나리오를 승인하고 완성 영상을 확인합니다.

## 왜 만들었나

포트폴리오에 넣을 프로젝트 데모 영상을 OBS로 찍고 DaVinci Resolve로 자르는 데 한 편에 2시간 넘게 걸렸습니다.
같은 화면을 다시 찍을 때마다 동작 순서와 타이밍이 달라져서 자막과 자르는 지점도 매번 다시 잡아야 했습니다.
그래서 조작을 시나리오로 고정하고, 조작마다 녹화 시각을 기록해 그 기록으로 편집하게 했습니다.

## 흐름

```
demos/<프로젝트>/brief.yaml      영상에 꼭 보여 줄 기능 (사람이 적음)
        │  에이전트가 README와 brief를 읽고 초안 작성
demos/<프로젝트>/scenario.yaml   클릭·입력·확인 단계와 자막
        │  dry_run으로 시험 → 사람이 approve
run_scenario  ── 화면 녹화(앱을 키오스크 전체 화면으로) + log.json(단계) + events.jsonl(모든 동작)
        │  싱크 표시로 녹화 시각 보정
edit.yaml     ── 에이전트가 get_frames로 보고 자막·자르기·확대 조정
        │
render        ── out/final.mp4 (자막 입힘, 인트로/아웃트로, 클릭 확대, 대기 빨리감기)
check         ── 길이, 자막 속도, 싱크, 실패 단계, 꼭 보여 줄 기능 포함 여부
```

- **시나리오**: `goto`, `click`, `type`, `upload`, `scroll`, `wait` 같은 단계마다 성공 확인(`expect`)과 자막이 붙습니다. 요소는 역할·라벨·텍스트로 찾고 화면 좌표는 쓰지 않습니다. 확인이 실패하면 그 촬영은 버리고 다시 찍습니다.
- **녹화**: 따로 설치할 녹화 프로그램 없이 StepCut이 직접 찍습니다. 실제 마우스는 영상에 들어가지 않고, 화면에 그린 커서가 클릭 위치를 보여 줍니다. 소리는 녹음하지 않습니다.
  - `screen` (기본): ffmpeg가 모니터를 초당 30장(`--fps 60`이면 60장)으로 찍습니다. 앱은 키오스크 전체 화면으로 띄워 알림·작업 표시줄·전체 화면 안내가 보이지 않게 하고, 클릭으로 열리는 OS 파일 창은 막습니다(업로드는 파일을 직접 넣습니다). 녹화하는 동안 화면을 차지합니다.
  - `screencast`: 브라우저가 화면을 그릴 때마다 보내는 프레임을 받아 영상으로 만듭니다. 싱크 오차가 3ms 안팎이고 `--hidden`으로 창을 숨긴 채 찍을 수 있지만, 1080p에서 움직이는 장면은 초당 10~15장이라 커서 이동이 덜 부드럽습니다.
  - 웹 UI에서는 녹화 버튼 옆에서 고릅니다.
- **시각 기록**: 녹화 파일 첫 프레임을 0초로 두고 드라이버 동작(커서 이동, 클릭, 입력), 페이지가 실제로 받은 이벤트, API 요청, 녹화 상태(프레임 수, 빠진 프레임)를 `events.jsonl`에 남깁니다. 촬영 시작과 끝에 화면 구석에 자홍색 칸을 몇 프레임 띄우고 영상에서 찾아 지연을 보정합니다.
- **편집**: 원본 로그는 바꾸지 않고 편집 결정만 `edit.yaml`에 쌓습니다. 렌더는 매번 처음부터 다시 만들어 결과가 같고, `undo`로 되돌릴 수 있습니다.

## 실행

준비물: Python 3.10, Google Chrome 또는 Playwright Chromium, Node.js(대상 웹 프로젝트용), Cursor agent CLI.

```powershell
cd D:\Claude\StepCut
py -3.10 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
copy .env.example .env   # CURSOR_API_KEY 채우기 (git에 들어가지 않음)
```

```powershell
.venv\Scripts\python -m stepcut approve demos\spritegen   # 시나리오 승인 (사람)
.venv\Scripts\python -m stepcut agent spritegen           # 에이전트가 영상 한 편 완성
```

에이전트 없이 직접 돌릴 수도 있습니다.

```powershell
.venv\Scripts\python -m stepcut run demos\spritegen --final            # 화면 녹화, 30fps
.venv\Scripts\python -m stepcut run demos\spritegen --fps 60
.venv\Scripts\python -m stepcut run demos\spritegen --recorder screencast --hidden   # 창 숨기고
.venv\Scripts\python -m stepcut check runs\SpriteGen\<시각>
```

결과는 `runs/<프로젝트>/<시각>/out/final.mp4`와 `captions.srt`입니다. Resolve에서 더 손볼 때는 `export-resolve`가 FCPXML과 SRT를 만듭니다 (확대와 카드는 MP4에만 들어갑니다).

### 웹 UI

```powershell
.venv\Scripts\python -m stepcut ui      # http://127.0.0.1:8790
```

영상 한 편을 6단계로 나눠, 한 번에 한 단계만 보여 줍니다. 위쪽 단계 표시줄에서 끝난 단계는 ✓, 지금 단계는 빨간색입니다.

| 단계 | 하는 일 | 끝나는 조건 |
| --- | --- | --- |
| ① 무엇을 보여 줄까 | 꼭 보여 줄 기능(brief)과 참고 자료 | 꼭 보여 줄 기능이 1개 이상 |
| ② 어떻게 찍을까 | 에이전트와 시나리오(클릭·입력·자막) 작성 | 꼭 보여 줄 기능이 모두 시나리오에 있음 |
| ③ 시험 실행 | 보이지 않는 브라우저로 끝까지 돌려 보기 | 지금 시나리오로 모든 단계 통과 |
| ④ 승인하고 녹화 | 승인(유료 단계 허용 여부), 녹화 방식·30/60fps 고르고 녹화 | 지금 시나리오로 녹화한 영상이 있음 |
| ⑤ 다듬기 | 채팅으로 고칠 점 말하기(멈춘 위치가 함께 전달) → 에이전트가 고치고 다시 렌더 | 마지막 편집 뒤 `check` 통과 |
| ⑥ 완성 | 최종 렌더, 유튜브 업로드 준비 | 마지막 편집 뒤 final.mp4 |

- **자동 되돌림**: 시나리오를 고치면 ③~⑥이 저절로 '다시 필요'가 됩니다(시험 통과와 승인이 시나리오 지문에 묶여 있습니다).
- **다시 녹화**: ⑤에서 편집으로 못 고치면 '같은 시나리오로 다시 녹화(④)' 또는 '시나리오 고치기(②)'로 돌아갑니다. 녹화는 늘 처음부터 끝까지 다시 찍고, 이전 녹화의 편집(자막·자르기·확대)은 같은 단계 id에 자동으로 옮겨집니다. 없어진 단계의 편집은 `edit.yaml`의 `carry_skipped`에 남습니다.
- **채팅**: 오른쪽에 접을 수 있게 붙어 있고, 위쪽 메뉴에서 Claude Code(기본)나 Cursor 모델을 고릅니다 (아래 "모델"). 보내는 메시지마다 지금 단계가 에이전트에게 함께 전달됩니다. 단계마다 자주 쓰는 부탁이 버튼으로 나옵니다. 대화는 프로젝트마다 이어집니다 (`demos/<프로젝트>/chat/`).
- **유튜브 업로드 준비**: `out/upload/`에 영상, 제목, 설명, 한국어 자막(.srt), 썸네일을 모으고 그 폴더와 유튜브 업로드 페이지를 엽니다. 올리기는 사람이 합니다. 제목과 설명은 복사 버튼으로 붙여 넣습니다.
- 승인과 녹화는 사람만 누를 수 있고, UI가 켜져 있는 동안 에이전트의 `run_scenario`는 거절됩니다. 에이전트는 `get_stage`로 지금 단계를 볼 수 있습니다.
- 127.0.0.1에서만 열리고, 사람 전용 동작은 서버를 켤 때마다 새로 만드는 토큰이 있어야 합니다.

### 참고 자료

`demos/<프로젝트>/refs/`에 파일을 두고 `brief.yaml`의 `references:`에 용도를 적습니다 (UI에 끌어 놓으면 자동). 용도는 `pacing`(흐름·속도), `must_look_like`(이런 화면이 나와야 함), `captions`(자막 말투), `style`, `info`입니다. 영상은 에이전트가 `view_reference`로 일정 간격 프레임과 장면 전환 시각을 봅니다. 모든 프로젝트에 공통인 규칙은 `demos/_style/`에 둡니다. `refs/`는 git에 넣지 않습니다.

### MCP 도구

`.cursor/mcp.json`(Cursor)과 `.mcp.json`(Claude Code)에 `stepcut` 서버가 등록되어 있습니다. 에이전트 규칙은 [AGENTS.md](AGENTS.md)에 있습니다.

| 분류 | 도구 |
| --- | --- |
| 프로젝트 | `list_projects`, `get_project`, `get_stage`, `set_feature`, `write_scenario`, `get_references`, `view_reference`, `add_reference` |
| 녹화 | `dry_run`, `run_scenario`, `get_job` |
| 보기 | `list_runs`, `get_run`, `get_events`, `get_frames` |
| 편집 | `set_caption`, `edit_step`(`take_from`으로 다른 녹화의 장면 쓰기), `set_order`(장면 순서), `step_takes`, `set_global`, `history`, `undo` |
| 출력 | `render`, `check`, `export_resolve` |

사람이 정하는 것은 세 가지이고 도구로는 넘을 수 없습니다: 시나리오 승인(`approve`, 시나리오 내용이 바뀌면 승인이 풀립니다), 돈이 나가는 단계(`approve --allow-paid`), 완성 영상 확인.

### 보여 줄 기능 제안

`demos/<프로젝트>/brief.yaml`의 `must_show`(꼭), `nice_to_show`(있으면 좋음), `avoid`(보이면 안 됨)에 적거나, 에이전트에게 "이 기능도 보여 줘"라고 말하면 `set_feature`로 적습니다. 시나리오 단계의 `feature:`와 연결되어 `check`가 완성 영상에 나오는지, 몇 초에 나오는지 알려 줍니다.

## 말 한마디로 끝까지

채팅에 "이 프로젝트 데모 영상 만들어 줘"라고 쓰면 에이전트가 README와 brief를 읽고 **계획 카드**를 올립니다. 무엇을 보여 줄지, 돈이 드는 단계(바깥 유료 AI 호출 등)가 있는지, 걸릴 시간이 적혀 있습니다.

- **▶ 시작하기**(유료 단계가 있으면 **유료 포함해서 시작** / **유료 빼고 시작**)를 누르면, 기능 정리 → 시나리오 → 시험 실행 → 녹화 → 확인·수정 → 렌더·검사 → 최종 렌더까지 묻지 않고 진행합니다. 6단계는 진행 상황으로 보입니다.
- 녹화는 보이지 않는 브라우저(`screencast`, hidden)로 해서 화면을 가리지 않습니다. 시작 버튼이 녹화 허락이 되며(6시간), 에이전트는 시험 실행을 통과한 지금 시나리오만 승인·녹화할 수 있습니다. 유료 단계는 유료 포함으로 시작했을 때만 찍습니다.
- 고칠 점은 채팅에 말하거나, 다듬기 단계의 편집기에서 직접 고칩니다. 영상을 멈추면 그 위치가 메시지에 붙어 "여기 자막 짧게"처럼 말해도 됩니다.
- 한 단계씩 직접 하고 싶으면 예전처럼 단계마다 버튼으로 진행할 수 있습니다.

## 다시 찍지 않고 다시 편집하기

녹화 원본은 그대로 두고 `edit.yaml`만 바꿉니다. 장면 빼기·자르기·속도·확대·자막 말고도 다음이 됩니다.

### 다듬기 단계의 실시간 편집기

다듬기(⑤)의 플레이어는 렌더한 영상이 아니라 **녹화 원본에 편집을 얹어 바로 재생**합니다. 컷·속도·확대·자막·인트로/아웃트로 카드가 렌더와 같은 계산으로 그려지므로, 고치면 기다림 없이 바로 보입니다. MP4 렌더는 ⑥ 최종 영상에서 한 번만 합니다.

- **자막**: 화면의 자막이나 아래 자막 줄을 두 번 눌러 직접 고칩니다(Enter 저장, Esc 취소). 화면의 자막을 끌어 위치를 옮기고, **이 위치를 모든 자막에** / **위치 기본**으로 전체를 맞춥니다(아래 띠 자막 스타일은 위치가 고정입니다).
- **장면**: 타임라인의 장면 블록을 끌어 순서를 바꾸고, 양 끝을 끌어 앞뒤를 자릅니다. 아래 장면 목록에서 ↑↓, 🎞(다른 녹화의 장면), ⊘/↺(빼기/되살리기).
- **↶ 되돌리기**(Ctrl+Z)는 손으로 한 편집과 에이전트의 편집을 같은 기록으로 하나씩 되돌립니다. Space 재생/멈춤, ←→ 1초(Shift 5초) 이동.
- 고칠 때마다 검사(`check`)를 바로 다시 해서 단계 표시가 따라옵니다. 검사는 편집 계획으로 하고, 검은 화면·멈춘 화면 검사만 최종 렌더 뒤에 합니다.
- 말로 고치려면 채팅에 적습니다. 멈춘 위치가 함께 전달됩니다.

- **장면 순서**: `order: [reveal-result, open, ...]` (적은 장면이 먼저, 나머지는 찍은 순서대로). UI에서는 타임라인에서 끌거나 장면 목록의 ↑↓.
- **다른 녹화의 장면**: `steps: {upload-character: {from: SpriteGen/20261127-133126}}`. 같은 단계 id가 있는 녹화라면 어느 것이든 쓸 수 있고, 크기가 다르면 맞춰 넣습니다. UI 장면 목록의 🎞. 그 장면이 원래 녹화에서 실패했어도 가져온 녹화에서 성공했으면 `check`는 통과합니다.
- 새 녹화로 편집을 이어 갈 때(`carry_edits`) 순서는 넘어가고, 다른 녹화에서 가져온 장면 설정은 넘어가지 않습니다.

## 실측 (SpriteGen, 2026-11-26)

`python -m stepcut agent spritegen` 한 번으로 Cursor agent가 dry_run → 녹화 → 미리보기·검사 → 최종 렌더까지 했습니다. 이때는 OBS로 녹화했습니다(지금은 뺐습니다).

| 항목 | StepCut | 직접 할 때 (OBS + Resolve) |
| --- | --- | --- |
| 영상 1편에 걸린 시간 | 4분 44초 (에이전트 시작부터 final.mp4까지) | 2시간 넘게 |
| 사람이 쓴 시간 | 승인 1번, 완성 영상 확인 | 녹화·자르기·자막 전부 |
| 촬영 / 재촬영 | 1번 / 0번 | — |
| 녹화 | 41.8초 (앱 창만, 1920×1080 60fps) | |
| 렌더 | 미리보기 약 6초, 최종 20초 | |
| 완성 영상 | 42.1초, 자막 9개, 클릭 확대 7곳, 인트로/아웃트로 | |
| 기록된 동작 | 138개 (`events.jsonl`) | |
| 싱크 | 화면 변화가 녹화에 담기기까지 224ms(13프레임) 지연을 영상의 표시로 찾아 보정, 시작·끝 차이 51ms는 선형 보정 | |
| 꼭 보여 줄 기능 | 4/4, 있으면 좋은 기능 2/2 | |

- 첫 에이전트 실행은 Cursor가 MCP 도구 호출을 막아 17초 만에 멈췄고, `.cursor/cli.json`에 `Mcp(stepcut:*)`만 허용한 뒤 통과했습니다. 위 시간은 두 번째 실행입니다.
- 에이전트가 찾은 StepCut 버그(녹화 작업 끝에 요약 저장 실패)는 고쳤습니다. 녹화와 렌더 결과에는 영향이 없었습니다.
- 유료 단계(실제 생성)는 승인하지 않아 건너뛰었고, 지난 생성 결과를 열어 보여 줍니다.

OBS를 뺀 뒤 자체 화면 녹화로 같은 시나리오를 찍은 결과(2026-11-27): 15단계 모두 통과, 30fps는 1,657프레임 / 60fps는 3,317프레임에 빠진 프레임 0, 녹화 시작 지연 약 0.45~0.77초는 싱크 표시로 보정, 시작·끝 차이 67~83ms는 선형 보정.

## 시나리오에 쓰는 것

- **화면 크기를 고정해 찍기** (`window: {mode: page, width, height, scale}`): 페이지를 CSS 크기(예: 1440x744)로 열고 `scale`배 화소로 찍습니다. 1440x744 × 4/3 = 1920x992이고, 아래에 자막 띠 88px를 붙이면 1920x1080이 됩니다. `screencast` 녹화에서만 됩니다.
- **휴대폰 화면** (`phone: {device: "Pixel 7", url}`): 같은 브라우저에 휴대폰 보기를 하나 더 엽니다. `do: switch, to: phone|main`으로 오가고, 휴대폰에서는 터치로 누르며 둥근 점이 손가락 자리를 보여 줍니다.
- **동작**: `goto` `click` `hover` `type`(`enter`) `select`(`value`/`index`) `upload` `scroll`(`block`) `wait` `pause` `accept_dialogs`에 더해
  - `drag` (대상 안의 `from`/`to`/`path`, 상자 비율 `[fx, fy]` 또는 가운데에서 `{dx, dy}` px), `move`, `wheel`(`dy`, `times`), `press`(`key`, `times`), `keys`(누르고 있기: `seq: [{key, hold}, {keys: [d, j], hold}, {down: w}, {up: w}, {wait}]`, `repeat`), `eval`(`js`), `slide`(range 입력을 0~1 값으로, 끌기를 놓치는 화면은 `click: true`), `switch`
  - 3D 화면처럼 요소가 없는 곳: `point: [x, y]`, `point_js: "() => [x, y]"`, `path_js`(끌기). 값은 CSS px입니다.
  - 대상에 `frame: <iframe 주소 일부>`를 붙이면 그 iframe 안에서 찾습니다.
- **확대** (`focus: {scale, target | point, at}`): 그 단계가 끝날 때까지 한곳을 확대합니다. 2초 안에 이어지는 확대는 빠졌다 들어가지 않고 옮겨 갑니다.
- **편집** (`edit:`): `style: band`(포트폴리오용 자막 띠와 카드), 단계마다 `edit: {zoom, wait, wait_speed, keep}`, `mosaic: [{box: [x, y, w, h], steps: [...]}]`(찍힌 화소 기준, IP나 폴더 경로 가리기), `crf`, `poster_at`.
- **포스터**: `final` 렌더가 `out/poster.jpg`를 만들고, 다른 장면은 `python -m stepcut poster runs\<프로젝트>\<시각> --at 초`로 다시 고릅니다.
- 게임 영상: `cursor: false`(그려 넣는 커서 숨김), `edit: {style: plain, intro: {enabled: false}, outro: {enabled: false}}`로 자막·카드 없이 만듭니다.
- `screencast`의 JPEG 품질은 `record: {jpeg_quality}`입니다. 높을수록 Chrome이 프레임을 덜 보냅니다 (MakerHub 화면에서 92는 약 13fps, 80은 약 23fps). 고정 크기 모드의 기본값은 80입니다.

## 한계

- 지금은 웹 프로젝트(Playwright)만 됩니다. Godot, Unreal 프로젝트는 드라이버를 따로 만들어야 합니다.
- `screen` 녹화 중에는 앱이 전체 화면을 덮어 그 사이에는 PC를 쓰기 어렵습니다. 그때 PC를 써야 하면 `screencast --hidden`을 씁니다(덜 부드러움).
- 무료 DaVinci Resolve는 외부 스크립트 연결이 막혀 있어 Resolve 자동 조작은 하지 않습니다. 최종 MP4는 ffmpeg로 만듭니다.
- 시나리오가 화면 문구(버튼 이름, "#23" 같은 결과 번호)에 기대므로 대상 앱 화면이 바뀌면 시나리오도 고쳐야 합니다.
- `check`는 길이·자막 속도·싱크·기능 포함·검은/멈춘 화면만 봅니다. 화면에 개인 정보가 보이는지는 사람이 확인해야 합니다.

## 모델

- 웹 UI 채팅: 입력창 위 메뉴에서 **Claude Code**(기본)와 Cursor 모델 중에서 고릅니다. 고른 값은 브라우저에 기억되고, 에이전트를 바꿔도 최근 대화를 넘겨 이어 갑니다.
  - **Claude Code**: 이 PC에 로그인된 `claude.exe`(`~/.local/bin`, 그다음 Claude 데스크톱 앱에 딸린 것)를 부릅니다. `CLAUDE*`·`ANTHROPIC*` 환경 변수를 빼고 넘기므로 로그인한 요금제로만 돌고 유료 API 키는 쓰지 않습니다. 쓸 수 있는 도구는 `stepcut` MCP 도구와 파일 읽기(Read·Glob·Grep)뿐이고, `run_scenario`(녹화는 사람 버튼만), 셸, 파일 쓰기, 웹, `.env` 읽기는 막혀 있습니다. 모델은 Claude Code 기본값을 씁니다.
  - **Cursor**: Cursor agent CLI + Cursor API. `.cursor/cli.json`이 같은 정도로 제한합니다.
  - 기본값 바꾸기: `.env`에 `STEPCUT_CHAT_MODEL=<모델 id>` (`claude`, `claude:sonnet` 같은 Claude Code 모델 별칭, 또는 Cursor 모델 id)
- `stepcut agent` 명령: Cursor agent CLI. 기본 모델은 **`composer-2.5`**이고, StepCut이 매번 `--model`로 넘기므로 PC의 Cursor CLI 설정(`~/.cursor/cli-config.json`)과 상관없습니다.
  - 기본값 바꾸기: `.env`에 `STEPCUT_AGENT_MODEL=<모델 id>` (`cursor-agent --list-models`로 목록 확인)
- Claude Code에서도 같은 MCP 도구로 쓸 수 있습니다.
- 이 도구는 Claude Code(`claude-opus-5-5`)로 만들었습니다.
