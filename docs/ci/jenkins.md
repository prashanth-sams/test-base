# Publishing from Jenkins

The same two paths as everywhere else — upload the report when the suite
finishes, or stream while it runs — expressed as a declarative pipeline. Nothing
here needs a Jenkins plugin; `curl` and the `test-base` CLI are the whole
integration.

## Before you start

Create the token on a machine that has Test Base installed:

```shell
$ test-base token create --label jenkins
```

Store the **token** as a *Secret text* credential (Manage Jenkins → Credentials)
with the id `test-base-token`. Put the **hash** in the server's
`TEST_BASE_API_TOKEN_HASHES`. Never put the token in the Jenkinsfile: a
Jenkinsfile is in version control, and Jenkins will helpfully print it.

Or keep the token in the server's own database, limited to this project's
results — run this where the server runs. There is then no hash to configure and
nothing to restart, and `test-base token revoke ci-payments` stops it working at
once:

```shell
$ test-base token create --name ci-payments --project payments-api
```

## Upload a report when the suite finishes

```groovy
pipeline {
  agent any

  environment {
    TEST_BASE_URL = 'https://test-base.internal'
    // Binds the credential to an environment variable for the whole pipeline.
    // Jenkins masks it in the console output; it is still worth never echoing it.
    TEST_BASE_TOKEN = credentials('test-base-token')
  }

  stages {
    stage('Test') {
      steps {
        // Do not let a failing suite abort the pipeline before the results are
        // published — that loses exactly the run you wanted to look at. Record
        // the failure and carry on to `post`.
        sh 'pytest --junitxml=results.xml || true'
      }
    }
  }

  post {
    // `always`, not `success`: the interesting runs are the failing ones.
    always {
      sh '''
        set -eu
        curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/imports" \
          -H "Authorization: Bearer $TEST_BASE_TOKEN" \
          -F "file=@results.xml" \
          -F "project=payments-api" \
          -F "team=payments" \
          -F "component=checkout" \
          -F "type=component" \
          -F "environment=ci" \
          -F "branch=${BRANCH_NAME:-$GIT_BRANCH}" \
          -F "commit=${GIT_COMMIT}" \
          -F "ci_provider=jenkins" \
          -F "pipeline_id=${BUILD_NUMBER}" \
          -F "pipeline_url=${BUILD_URL}"
      '''
      junit 'results.xml'   // keep Jenkins' own view as well, if you use it
    }
  }
}
```

`--fail-with-body` is not optional. Without it `curl` exits 0 on a 4xx, the stage
goes green, and nothing was published. With it you get the server's
`{"error": ..., "message": ...}` in the console and a red stage.

`set -eu` matters for the same reason: a `sh` step reports the exit status of the
*last* command, so without `-e` a failing `curl` in the middle of a script is
invisible.

If Python is on the agent, the CLI reads better and does the same thing:

```groovy
      sh '''
        set -eu
        pip install --quiet test-base
        test-base publish results.xml \
          --url "$TEST_BASE_URL" \
          --project payments-api --team payments --type component \
          --branch "${BRANCH_NAME:-$GIT_BRANCH}" --commit "$GIT_COMMIT" \
          --pipeline-id "$BUILD_NUMBER" --pipeline-url "$BUILD_URL" \
          --token-env TEST_BASE_TOKEN
      '''
```

`--token-env` names the variable; the value never appears in the command line,
where it would be visible in `ps` to anything else on the agent and captured by
any build step that traces its commands.

## Parallel stages that belong to one run

Jenkins `parallel` stages each produce their own report. Published separately
they become three unrelated runs. Give every branch the same `--run-key` — the
build's `BUILD_TAG` is unique per build — and its own `--shard`; the server
turns the key into one run id, so there is no id to generate up front:

```groovy
pipeline {
  agent any
  environment {
    TEST_BASE_URL = 'https://test-base.internal'
    TEST_BASE_TOKEN = credentials('test-base-token')
  }

  stages {
    stage('Test') {
      parallel {
        stage('unit')        { steps { shardedTests('unit', '1/3') } }
        stage('integration') { steps { shardedTests('integration', '2/3') } }
        stage('e2e')         { steps { shardedTests('e2e', '3/3') } }
      }
    }
  }
}

// Each branch publishes its shard into the run BUILD_TAG names.
void shardedTests(String name, String shard) {
  sh """
    set -eu
    pytest --junitxml=${name}.xml --shard=${shard} || true
    test-base publish ${name}.xml \
      --url "\$TEST_BASE_URL" \
      --project payments-api --team payments --type component \
      --run-key "\$BUILD_TAG" --shard ${shard} \
      --branch "\${BRANCH_NAME:-\$GIT_BRANCH}" --commit "\$GIT_COMMIT" \
      --token-env TEST_BASE_TOKEN
  """
}
```

The run stays `running` until all three shards are in, in whatever order they
arrive, and then takes its status from all of them. A branch with several
report files passes them all to one `publish`; they land together or not at
all. Re-running a branch is safe: an identical report changes nothing, and a
re-run that turns a failure green adds an attempt — the test shows as flaky
rather than the failure disappearing. A branch that dies before publishing
leaves the run waiting for its shard; close it with
`POST /api/v1/runs/{id}/finish`.

## Streaming while the suite runs

```groovy
    stage('Open the run') {
      steps {
        script {
          env.TEST_BASE_RUN_ID = sh(returnStdout: true, script: '''
            set -eu
            curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/runs" \
              -H "Authorization: Bearer $TEST_BASE_TOKEN" \
              -H 'content-type: application/json' \
              -d '{"project_key":"payments-api","test_type":"e2e",
                   "context":{"ci_provider":"jenkins"}}' \
              | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])"
          ''').trim()
        }
      }
    }
    // … the suite posts to /api/v1/runs/$TEST_BASE_RUN_ID/events as tests finish …
    stage('Close the run') {
      steps {
        sh '''
          set -eu
          curl --fail-with-body -sS -X POST \
            "$TEST_BASE_URL/api/v1/runs/$TEST_BASE_RUN_ID/finish" \
            -H "Authorization: Bearer $TEST_BASE_TOKEN" \
            -H 'content-type: application/json' -d '{}'
        '''
      }
    }
```

An aborted build never reaches the close stage, and the run stays open in the
dashboard. That is the honest representation: nobody told Test Base it finished.

## Gate the build

After the tests have published, one step asks Test Base for the run's verdict
against the project's [quality gate](../quality-gates.md) and fails the build
when the gate does — 0 passed, 1 failed, 75 still running:

```groovy
    stage('Quality gate') {
      steps {
        sh '''
          set -eu
          test-base gate check \
            --url "$TEST_BASE_URL" \
            --project payments-api \
            --run-key "$BUILD_TAG" \
            --wait 10m
        '''
      }
    }
```

A multibranch pipeline building GitHub pull requests can post the verdict to the
pull request too. Jenkins is not GitHub Actions, so name what Actions would have
provided: the repository, the commit, and `GITHUB_TOKEN` from a credential that
may write commit statuses (a classic token's `repo:status` scope, or a
fine-grained token's *Commit statuses: write*):

```groovy
        withCredentials([string(credentialsId: 'github-status-token', variable: 'GITHUB_TOKEN')]) {
          sh '''
            set -eu
            # On a pull request build, CHANGE_ID is its number: comment there too.
            test-base gate check --url "$TEST_BASE_URL" --project payments-api \
              --run-key "$BUILD_TAG" --wait 10m \
              --github --repo acme/payments-api --sha "$GIT_COMMIT" \
              ${CHANGE_ID:+--pr "$CHANGE_ID" --comment}
          '''
        }
```

`--gitlab` does the same for GitLab, with `--repo` the project's id or path and a
token in `GITLAB_TOKEN`.

## A scripted-pipeline equivalent

```groovy
node {
  checkout scm
  withCredentials([string(credentialsId: 'test-base-token', variable: 'TEST_BASE_TOKEN')]) {
    try {
      sh 'pytest --junitxml=results.xml'
    } finally {
      sh '''
        set -eu
        test-base publish results.xml \
          --url https://test-base.internal \
          --project payments-api --type component \
          --token-env TEST_BASE_TOKEN
      '''
    }
  }
}
```

`try`/`finally` is the scripted equivalent of `post { always { … } }`, and
`withCredentials` scopes the token to the block instead of the whole build.

## Things that go wrong

| Symptom | Cause |
|---|---|
| Stage green, nothing published | `curl` without `--fail-with-body`, or a `sh` script without `set -e`. |
| Results only for passing builds | Publishing in `post { success }` instead of `post { always }`, or a failing `pytest` aborting the stage. |
| One run per parallel branch | The branches did not share `--run-key`. |
| The run never leaves `running` | A shard never published — its branch failed before the publish step. Close the run with `POST /api/v1/runs/{id}/finish`. |
| `401 unauthorized` | The credential id does not match, so the variable is empty. |
| Branch shows as `origin/main` | `GIT_BRANCH` includes the remote. Prefer `BRANCH_NAME` on a multibranch pipeline. |
| Token visible in the console | It was passed as an argument instead of through `--token-env`. |
