#include "nestor/fleet_intake.hpp"

#include "nestor/store.hpp"
#include "nestor/trace_context.hpp"

#include <algorithm>
#include <array>
#include <iomanip>
#include <openssl/evp.h>
#include <regex>
#include <set>
#include <sstream>

namespace nestor {
namespace {
void require(bool condition, const char* code, int status = 409) {
  if (!condition) throw IntakeError(code, status);
}

bool identifier(const std::string& value) {
  return std::regex_match(value, std::regex("[a-z0-9][a-z0-9_-]{7,63}"));
}

std::string digest(const std::string& value) {
  std::array<unsigned char, EVP_MAX_MD_SIZE> bytes{};
  unsigned int size = 0;
  require(EVP_Digest(value.data(), value.size(), bytes.data(), &size, EVP_sha256(), nullptr) == 1,
          "digest_unavailable", 503);
  std::ostringstream result;
  result << std::hex << std::setfill('0');
  for (unsigned int i = 0; i < size; ++i) result << std::setw(2) << static_cast<int>(bytes[i]);
  return result.str();
}

bool hex_digest(const json& value) {
  return value.is_string() &&
         std::regex_match(value.get<std::string>(), std::regex("[a-f0-9]{64}"));
}

bool timestamp(const json& value) {
  return value.is_string() &&
         std::regex_match(value.get<std::string>(),
                          std::regex("[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T"
                                     "([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z"));
}

std::string canonical_repository(std::string value) {
  std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) {
    return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : static_cast<char>(c);
  });
  require(std::regex_match(value, std::regex("[a-z0-9_-]+/[a-z0-9_.-]+")) && value.size() <= 200 &&
              value.find("..") == std::string::npos,
          "invalid_work_repository", 400);
  return value;
}

std::string repository_name(std::string value) {
  require(std::regex_match(value, std::regex("[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")) &&
              value.size() <= 200 && value.find("..") == std::string::npos,
          "invalid_work_repository", 400);
  return canonical_repository(std::move(value));
}

bool valid_assignee(const std::string& value) {
  if (value.empty() || value.size() > 39 || value.front() == '-' || value.back() == '-' ||
      value.find("--") != std::string::npos)
    return false;
  return std::all_of(value.begin(), value.end(), [](unsigned char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-';
  });
}

FactoryIntakeConfig normalize_factory_config(FactoryIntakeConfig config) {
  const bool configured =
      !config.assignee.empty() || !config.label.empty() || !config.allowed_repositories.empty();
  if (!configured) return {};
  require(valid_assignee(config.assignee) && !config.allowed_repositories.empty(),
          "fleet_factory_configuration_invalid", 503);
  if (config.label.empty()) config.label = "state:needs-research";
  require(config.label == "state:needs-research", "fleet_factory_configuration_invalid", 503);
  std::vector<std::string> repositories;
  for (const auto& raw : config.allowed_repositories) {
    const auto start = raw.find_first_not_of(" \t");
    const auto end = raw.find_last_not_of(" \t");
    require(start != std::string::npos, "fleet_factory_configuration_invalid", 503);
    auto canonical = raw.substr(start, end - start + 1);
    std::transform(canonical.begin(), canonical.end(), canonical.begin(), [](unsigned char c) {
      return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : static_cast<char>(c);
    });
    require(std::regex_match(canonical, std::regex("[a-z0-9_-]+/[a-z0-9_.-]+")) &&
                canonical.size() <= 200 && canonical.find("..") == std::string::npos,
            "fleet_factory_configuration_invalid", 503);
    if (std::find(repositories.begin(), repositories.end(), canonical) == repositories.end())
      repositories.push_back(std::move(canonical));
  }
  config.allowed_repositories = std::move(repositories);
  return config;
}

std::set<std::string> named_values(const json& value, const char* field) {
  if (!value.contains(field)) return {};
  const auto& items = value[field];
  require(items.is_array(), "intake_issue_conflict");
  std::set<std::string> names;
  for (const auto& item : items) {
    if (item.is_string()) {
      names.insert(item.get<std::string>());
    } else {
      require(item.is_object() && item.contains("name") && item["name"].is_string() ||
                  item.is_object() && item.contains("login") && item["login"].is_string(),
              "intake_issue_conflict");
      const auto& name = item.contains("name") ? item["name"] : item["login"];
      names.insert(name.get<std::string>());
    }
  }
  return names;
}

void validate_record(const json& record, const std::string& id) {
  require(record.is_object(), "intake_record_invalid");
  const std::set<std::string> fields{"schema",     "intakeId", "workRepository", "requestDigest",
                                     "bodyDigest", "phase",    "generation",     "createdAt",
                                     "attemptId",  "issue",    "receipt"};
  for (const auto& [key, value] : record.items())
    require(fields.contains(key), "intake_record_invalid");
  for (const auto& key : {"schema", "intakeId", "workRepository", "phase", "createdAt"})
    require(record.contains(key) && record[key].is_string() &&
                record[key].get_ref<const std::string&>().size() <= 200,
            "intake_record_invalid");
  require(record.value("schema", "") == "hi/nestor/intake/v1" &&
              record.value("intakeId", "") == id && record.contains("generation") &&
              record["generation"].is_number_integer() && record["generation"] == 1 &&
              hex_digest(record.value("requestDigest", json())) &&
              hex_digest(record.value("bodyDigest", json())) && record.contains("createdAt") &&
              record["createdAt"].is_string() && record.contains("workRepository") &&
              record["workRepository"].is_string(),
          "intake_record_invalid");
  require(timestamp(record["createdAt"]), "intake_record_invalid");
  const auto stored_repo = record["workRepository"].get<std::string>();
  require(std::regex_match(stored_repo, std::regex("[a-z0-9_-]+/[a-z0-9_.-]+")) &&
              stored_repo.find("..") == std::string::npos,
          "intake_record_invalid");
  const auto phase = record.value("phase", "");
  require(phase == "prepared" || phase == "creating" || phase == "created",
          "intake_record_invalid");
  if (phase != "prepared")
    require(
        record.contains("attemptId") && record["attemptId"].is_string() &&
            std::regex_match(record["attemptId"].get<std::string>(), std::regex("[a-f0-9]{32}")),
        "intake_record_invalid");
  else
    require(!record.contains("attemptId"), "intake_record_invalid");
  require((phase == "created") == record.contains("issue") &&
              (phase == "created") == record.contains("receipt"),
          "intake_record_invalid");
  if (phase == "created") {
    const auto& issue = record["issue"];
    const auto& receipt = record["receipt"];
    require(issue.is_object() && issue.size() == 3 &&
                issue.value("repository", json()) == record["workRepository"] &&
                issue.contains("number") && issue["number"].is_number_integer() &&
                issue["number"].get<int64_t>() > 0,
            "intake_record_invalid");
    require(issue.value("url", json()) ==
                "https://github.com/" + record["workRepository"].get<std::string>() + "/issues/" +
                    std::to_string(issue["number"].get<int64_t>()),
            "intake_record_invalid");
    require(receipt.is_object() && receipt.size() == 2 &&
                receipt.value("kind", json()) == "confirmed_issue" &&
                receipt.contains("observedAt") && receipt["observedAt"].is_string() &&
                timestamp(receipt["observedAt"]),
            "intake_record_invalid");
  }
}

json issue_reference(const json& issue, const std::string& repo, const std::string& title,
                     const std::string& body, const std::string& label,
                     const std::string& assignee) {
  require(issue.is_object() && !issue.contains("pull_request") && issue.contains("number") &&
              issue["number"].is_number_integer() && issue["number"].get<int64_t>() > 0 &&
              issue.value("title", "") == title && issue.value("body", "") == body,
          "intake_issue_conflict");
  if (!label.empty())
    require(named_values(issue, "labels").contains(label) &&
                named_values(issue, "assignees").contains(assignee),
            "intake_issue_conflict");
  const auto number = issue["number"].get<int64_t>();
  const auto url = "https://github.com/" + repo + "/issues/" + std::to_string(number);
  auto actual_url = issue.value("html_url", "");
  std::transform(actual_url.begin(), actual_url.end(), actual_url.begin(), [](unsigned char c) {
    return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : static_cast<char>(c);
  });
  require(actual_url == url, "intake_issue_conflict");
  return {{"repository", repo}, {"number", number}, {"url", url}};
}
}  // namespace

FleetIntake::FleetIntake(std::shared_ptr<IntakeRepository> repository, FactoryIntakeConfig factory)
    : repository_(std::move(repository)), factory_(normalize_factory_config(std::move(factory))) {}

json FleetIntake::submit(const json& request) {
  require(repository_ != nullptr, "fleet_intake_unavailable", 503);
  require(request.is_object() && request.size() == 5 && request.contains("schema") &&
              request["schema"].is_string() &&
              request.value("schema", "") == "hi/nestor/intake-request/v1" &&
              request.contains("intakeId") && request["intakeId"].is_string() &&
              request.contains("workRepository") && request["workRepository"].is_string() &&
              request.contains("title") && request["title"].is_string() &&
              request.contains("body") && request["body"].is_string(),
          "invalid_intake_request", 400);
  const auto id = request["intakeId"].get<std::string>();
  const auto repo = repository_name(request["workRepository"].get<std::string>());
  if (!factory_.allowed_repositories.empty() &&
      std::find(factory_.allowed_repositories.begin(), factory_.allowed_repositories.end(), repo) ==
          factory_.allowed_repositories.end())
    throw IntakeError("repository_not_allowlisted", 400);
  const auto title = request["title"].get<std::string>();
  require(identifier(id) && !title.empty() && title.size() <= 256 &&
              request["body"].get_ref<const std::string&>().size() <= 60000,
          "invalid_intake_request", 400);
  auto canonical = request;
  canonical["workRepository"] = repo;
  const auto request_digest = digest(canonical.dump());
  const auto marker = "<!-- nestor:fleet-intake:v1 id=" + id + " digest=" + request_digest + " -->";
  const auto body = request["body"].get<std::string>() + "\n\n" + marker;
  require(request["body"].get_ref<const std::string&>().find("nestor:fleet-intake:") ==
              std::string::npos,
          "reserved_intake_marker", 400);

  auto write = [&](const std::string& sha, const json& document) {
    const auto result = repository_->replace(id, sha, document);
    require(result.document == document && !result.sha.empty(), "intake_write_unconfirmed", 503);
    return result;
  };
  auto record = repository_->read(id);
  if (!record) {
    record = write("", {{"schema", "hi/nestor/intake/v1"},
                        {"intakeId", id},
                        {"workRepository", repo},
                        {"requestDigest", request_digest},
                        {"bodyDigest", digest(body)},
                        {"phase", "prepared"},
                        {"generation", 1},
                        {"createdAt", detail::now_iso8601()}});
  }
  validate_record(record->document, id);
  require(record->document["requestDigest"] == request_digest &&
              record->document["bodyDigest"] == digest(body) &&
              record->document["workRepository"] == repo,
          "intake_request_conflict");
  if (record->document["phase"] == "created") return record->document;

  json issue;
  if (record->document["phase"] == "prepared") {
    auto creating = record->document;
    creating["phase"] = "creating";
    creating["attemptId"] = detail::generate_trace_id();
    record = write(record->sha, creating);
    // No automatic retry is permitted after this boundary. A timeout does not
    // prove that GitHub rejected creation, or that this process has stopped.
    issue = repository_->create_issue(repo, title, body, factory_.label, factory_.assignee);
  } else {
    std::vector<json> candidates;
    for (const auto& candidate : repository_->issues(repo)) {
      if (candidate.is_object() && candidate.contains("body") && candidate["body"].is_string() &&
          candidate["body"].get_ref<const std::string&>().find(marker) != std::string::npos)
        candidates.push_back(candidate);
    }
    require(candidates.size() == 1, candidates.empty() ? "intake_creation_requires_reconciliation"
                                                       : "intake_duplicate_issues");
    issue = candidates.front();
  }
  const auto reference =
      issue_reference(issue, repo, title, body, factory_.label, factory_.assignee);
  auto created = record->document;
  created["phase"] = "created";
  created["issue"] = reference;
  created["receipt"] = {{"kind", "confirmed_issue"}, {"observedAt", detail::now_iso8601()}};
  return write(record->sha, created).document;
}
json FleetIntake::get(const std::string& id) {
  require(repository_ != nullptr, "fleet_intake_unavailable", 503);
  require(identifier(id), "invalid_intake_id", 400);
  const auto record = repository_->read(id);
  require(record.has_value(), "intake_not_found", 404);
  validate_record(record->document, id);
  return record->document;
}
}  // namespace nestor
