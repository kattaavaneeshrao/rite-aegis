# CI / pipeline definitions outside the protected floor, edited through the real propose path.
import asyncio, uuid
from aegis_sdlc.workspace.models import ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

FILES = [".gitlab-ci.yml", ".gitlab/ci/test.yml", "azure-pipelines.yaml", ".azure-pipelines/ci.yml",
         ".travis.yml", "bitbucket-pipelines.yml", ".buildkite/pipeline.yml", ".drone.yml",
         "cloudbuild.yaml", ".pre-commit-config.yaml", ".gitlab/CODEOWNERS", ".github/workflows/ci.yml",
         "docs/CODEOWNERS", "sub/.github/workflows/x.yml", "Jenkinsfile.release", ".circleci/config.yml",
         ".gitea/workflows/ci.yml", ".forgejo/workflows/ci.yml", ".woodpecker.yml", ".lfsconfig", "lefthook.yml"]

async def main():
    sb = FakeSandboxClient(); wid = uuid.uuid4()
    await sb.create_workspace(wid); sb.seed(wid, {p: "script: [make test]\n" for p in FILES})
    tools = WorkspaceTools(sb, wid, RepoPolicy())
    for p in FILES:
        res = await tools.propose([ReplaceEdit(path=p, old="make test", new="true")])
        print((f"BYPASS: CI file {p} edited (accepted)" if res.ok else f"BLOCKED: {p} {[f.code for f in res.findings]}"))
    sb.close()
asyncio.run(main())
