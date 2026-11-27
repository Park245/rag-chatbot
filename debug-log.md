# Debug log (3주차 RAG 챗봇 MVP)

## 1. Claude 3 Haiku 모델 호출 실패 (2026-11-27)
- 증상: Bedrock 모델 접근 확인 중 `apac.anthropic.claude-3-haiku-20240307-v1:0` 호출 시 `ResourceNotFoundException: This model version has reached the end of its life.`
- 원인: 서울 리전 목록에 프로필은 남아 있었지만 Claude 3 Haiku는 지원이 끝난(EOL) 모델이었음
- 해결: 현재 지원되는 `global.anthropic.claude-haiku-4-5-20251001-v1:0`(Claude Haiku 4.5)로 변경
- 확인: 같은 테스트 호출에서 정상 응답 수신

## 2. IAM 정책 등록 실패 (2026-11-27)
- 증상: chat Lambda 역할에 인라인 정책 등록 시 `MalformedPolicyDocument: The policy failed legacy parsing`
- 원인 찾기: 처음에는 리전을 비운 Bedrock ARN을 의심해 빼 보았지만 같은 오류가 남. 정책 문장을 하나씩 따로 등록해 보니 DynamoDB 문장만 실패했고, 파일을 열어 보니 ARN이 `888913588218able/RagChatHistory`로 잘려 있었음
- 원인: 정책 파일을 zsh heredoc으로 만들면서 `$A:table`의 `:t`, `$A:log-group`의 `:l`을 zsh가 변수 꾸밈 기호(modifier)로 해석해 글자가 사라짐. ingest 정책도 로그 ARN이 같은 이유로 잘못 저장되어 있었음
- 해결: 두 정책 파일의 ARN을 바로잡고 다시 등록. 리전을 비운 Bedrock ARN(전역 추론 프로필용)도 다시 넣어 정상 등록됨
- 재발: Lambda 생성 때도 `arn:aws:iam::$A:role/...`의 `:r`이 같은 이유로 사라져 `888913588218ole/rag-ingest-role`이 되어 `ValidationException` 발생. 변수를 `${A}`처럼 중괄호로 감싸 해결
- 확인: 두 역할 모두 put-role-policy 성공, Lambda 2개 생성 성공, 정책 파일의 ARN 전체를 출력해 확인

## 3. Lambda에서 Claude 호출 실패 (2026-11-27)
- 증상: 질문 답변 Lambda 테스트 시 `ResourceNotFoundException: Model use case details have not been submitted for this account. Fill out the Anthropic use case details form before using the model.` 같은 시각 CLI에서 다시 호출해도 같은 오류
- 원인: Anthropic 모델은 계정마다 처음 한 번 사용 사례(use case) 양식을 제출해야 쓸 수 있음. 처음 시험 호출은 통과했지만 이후 호출부터 막힘
- 해결: Bedrock 콘솔(Model catalog)에서 Anthropic 사용 사례 양식을 제출함. 서울 콘솔 목록에는 Claude Haiku 5.5만 보였지만 양식은 계정 단위라 그대로 적용됨
- 확인: 제출 후 Claude Haiku 4.5 호출 성공, Lambda를 통한 답변 생성 성공

## 4. 근육통 질문에 안전 안내가 표시되지 않음 (2026-11-27)
- 증상: 대표 질문 "운동 후 근육통이 이틀째인데 쉬어도 되나요?"의 응답이 `safety=false`로 와서, 통증 질문인데도 "진단과 처방이 아니며 전문가 상담이 필요합니다" 문구가 답변에 붙지 않음
- 원인: 안전 질문을 찾는 단어 목록에 "통증", "아파"는 있었지만 "근육통", "쑤셔", "결리" 같은 표현이 없었음
- 해결: 단어 목록에 근육통, 쑤셔, 결리를 추가하고 Lambda 재배포
- 확인: 같은 질문을 CloudFront 주소에서 다시 보내 답변 아래에 안전 안내 문구가 표시되는 것 확인
