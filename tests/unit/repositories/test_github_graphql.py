"""Tests for GitHub GraphQL client functionality."""

import pytest
from unittest.mock import Mock, patch

from blarify.repositories.version_control.github import GitHub


class TestGitHubGraphQLClient:
    """Test GraphQL client methods in GitHub class."""

    def test_graphql_query_construction(self):
        """Test the lightweight blame query for a branch ref."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        query, variables = github._build_blame_query("file.py", "main")  # pyright: ignore[reportPrivateUsage]

        assert "repository(owner:$owner, name:$name)" in query
        assert "ref(qualifiedName: $ref)" in query
        assert "blame(path: $path)" in query
        assert variables == {"owner": "owner", "name": "repo", "ref": "main", "path": "file.py"}

    def test_graphql_response_parsing(self):
        """Test parsing of the lightweight blame response into SHAs and line ranges."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        response = {
            "data": {
                "repository": {
                    "ref": {
                        "target": {
                            "blame": {
                                "ranges": [
                                    {"startingLine": 10, "endingLine": 15, "commit": {"oid": "abc123"}},
                                    {"startingLine": 16, "endingLine": 18, "commit": {"oid": "def456"}},
                                ]
                            }
                        }
                    }
                }
            }
        }

        commits = github._parse_blame_response(response)  # pyright: ignore[reportPrivateUsage]

        assert [commit.sha for commit in commits] == ["abc123", "def456"]
        assert commits[0].line_ranges[0].start == 10
        assert commits[0].line_ranges[0].end == 15
        assert commits[1].line_ranges[0].start == 16
        assert commits[1].line_ranges[0].end == 18

    def test_graphql_error_handling(self):
        """Test handling of GraphQL errors."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        # Test with GraphQL error response
        response = {"errors": [{"message": "Not found"}]}

        with pytest.raises(Exception) as exc_info:
            github._parse_blame_response(response)  # pyright: ignore[reportPrivateUsage]

        assert "GraphQL error" in str(exc_info.value)

    def test_graphql_query_execution(self):
        """Test execution of GraphQL queries."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        # Mock the session.post method
        with patch.object(github.session, "post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"data": {"repository": {"object": {"blame": {"ranges": []}}}}}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response

            # Execute GraphQL query
            github._execute_graphql_query("query { repository { name } }", {"owner": "owner", "name": "repo"})  # pyright: ignore[reportPrivateUsage]

            # Verify the request was made correctly
            mock_post.assert_called_once()
            call_args = mock_post.call_args
            assert call_args[0][0] == "https://api.github.com/graphql"
            assert "query" in call_args[1]["json"]
            assert "variables" in call_args[1]["json"]

    def test_blame_query_with_default_ref(self):
        """Test blame query resolves the default HEAD ref to the main branch."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        _, variables = github._build_blame_query("file.py")  # pyright: ignore[reportPrivateUsage]

        assert variables["ref"] == "main"

    def test_multiple_blame_ranges_consolidation(self):
        """Test that multiple blame ranges for same commit are consolidated."""
        github = GitHub(token="test", repo_owner="owner", repo_name="repo")

        response = {
            "data": {
                "repository": {
                    "object": {
                        "blame": {
                            "ranges": [
                                {
                                    "startingLine": 10,
                                    "endingLine": 15,
                                    "commit": {
                                        "oid": "abc123",
                                        "committedDate": "2024-01-01T00:00:00Z",
                                        "message": "Fix bug",
                                        "author": {"name": "John", "email": "john@example.com", "user": None},
                                        "committer": {"name": "John", "email": "john@example.com", "user": None},
                                        "url": "https://github.com/owner/repo/commit/abc123",
                                        "associatedPullRequests": {"nodes": []},
                                    },
                                },
                                {
                                    "startingLine": 20,
                                    "endingLine": 25,
                                    "commit": {
                                        "oid": "abc123",  # Same commit
                                        "committedDate": "2024-01-01T00:00:00Z",
                                        "message": "Fix bug",
                                        "author": {"name": "John", "email": "john@example.com", "user": None},
                                        "committer": {"name": "John", "email": "john@example.com", "user": None},
                                        "url": "https://github.com/owner/repo/commit/abc123",
                                        "associatedPullRequests": {"nodes": []},
                                    },
                                },
                            ]
                        }
                    }
                }
            }
        }

        commits = github._parse_blame_response(response)  # pyright: ignore[reportPrivateUsage]

        # Should consolidate to single commit with multiple line ranges
        assert len(commits) == 1
        assert commits[0].sha == "abc123"
        assert [(r.start, r.end) for r in commits[0].line_ranges] == [(10, 15), (20, 25)]
