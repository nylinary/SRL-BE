// Настройки сервиса SRL-BE на Railway (Infrastructure as Code). Пришёл на смену
// railway.json: тот формат Railway перестаёт читать 2027-01-01.
//
// При деплое Railway этот файл НЕ читает: настройки хранятся у самого сервиса, а файл
// применяется командой `railway config plan` / `railway config apply` (docs/deployment.md).
import { defineRailway, github, project, service } from "railway/iac";

// Файл владеет только сервисом SRL-BE: фронтенд и Postgres он не меняет и не удаляет.
export const partial = "SRL-BE";

export default defineRailway((ctx) => {
  const prod = ctx.isEnvironment("prod");

  return project("SRL", {
    // Переменные окружения задаются в Railway: репозиторий публичный.
    variables: { managed: false },
    resources: [
      service("SRL-BE", {
        source: github("nylinary/SRL-BE", {
          branch: prod ? "main" : "rework",
          checkSuites: false,
        }),
        build: {
          builder: "RAILPACK",
          buildCommand: "uv sync --extra optimizer --locked --no-dev",
        },
        deploy: {
          startCommand:
            "alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT",
          restartPolicyType: "ON_FAILURE",
        },
        replicas: { "europe-west4-drams3a": 1 },
        networking: {
          serviceDomains: {
            [prod
              ? "gitbook-questions-repetition-production.up.railway.app"
              : "srl-be-dev.up.railway.app"]: { port: 8080 },
          },
          privateNetworkEndpoint: "gitbook-questions-repetition",
        },
      }),
    ],
  });
});
