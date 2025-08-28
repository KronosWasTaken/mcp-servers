"""MCP Server for GitHub and Jira Integration"""

import asyncio
import json
import logging
import os
import secrets
import webbrowser
import subprocess
import platform
import sys
from typing import Any, Dict, List, Optional, Union
from urllib.parse import quote, urlencode
from http.server import HTTPServer, BaseHTTPRequestHandler
import threading
import time

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import (
    Resource,
    Tool,
    TextContent,
    ImageContent,
    EmbeddedResource,
    LoggingLevel,
    Prompt,
    PromptArgument,
)
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load environment variables with fallback to mcp_config.json
def load_config():
    global GITHUB_TOKEN, JIRA_URL, JIRA_CLIENT_ID, JIRA_CLIENT_SECRET, JIRA_ACCESS_TOKEN, JIRA_REFRESH_TOKEN
    
    # First try environment variables (from .env file)
    GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
    JIRA_URL = os.getenv("JIRA_URL")
    JIRA_CLIENT_ID = os.getenv("JIRA_CLIENT_ID")
    JIRA_CLIENT_SECRET = os.getenv("JIRA_CLIENT_SECRET")
    JIRA_ACCESS_TOKEN = os.getenv("JIRA_ACCESS_TOKEN")
    JIRA_REFRESH_TOKEN = os.getenv("JIRA_REFRESH_TOKEN")
    
    # If not found, try to load from mcp_config.json (fallback)
    if not all([JIRA_URL, JIRA_CLIENT_ID, JIRA_CLIENT_SECRET]):
        try:
            config_path = "mcp_config.json"
            if os.path.exists(config_path):
                with open(config_path, 'r') as f:
                    config = json.load(f)
                    mcp_server = config.get("mcpServers", {}).get("github-jira", {})
                    env_vars = mcp_server.get("env", {})
                    
                    if not JIRA_URL and env_vars.get("JIRA_URL"):
                        JIRA_URL = env_vars["JIRA_URL"]
                    if not JIRA_CLIENT_ID and env_vars.get("JIRA_CLIENT_ID"):
                        JIRA_CLIENT_ID = env_vars["JIRA_CLIENT_ID"]
                    if not JIRA_CLIENT_SECRET and env_vars.get("JIRA_CLIENT_SECRET"):
                        JIRA_CLIENT_SECRET = env_vars["JIRA_CLIENT_SECRET"]
                    if not GITHUB_TOKEN and env_vars.get("GITHUB_TOKEN"):
                        GITHUB_TOKEN = env_vars["GITHUB_TOKEN"]
                        
                logger.info(f"Loaded configuration from {config_path} (fallback)")
            else:
                logger.warning(f"Configuration file {config_path} not found")
        except Exception as e:
            logger.error(f"Error loading configuration: {e}")
    
    # Log what we loaded (without exposing sensitive data)
    logger.info(f"Configuration loaded - JIRA_URL: {JIRA_URL}, Client ID: {JIRA_CLIENT_ID[:8] if JIRA_CLIENT_ID else 'None'}...")

# Load configuration
load_config()

mcp = FastMCP("github-jira-integration")

github_client = httpx.AsyncClient(
    headers={
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "MCP-GitHub-Jira-Server/1.0"
    } if GITHUB_TOKEN else None
)

jira_client = None
github_user = None
jira_user = None
oauth_server = None
oauth_code = None

async def get_github_user() -> Optional[str]:
    global github_user
    if not GITHUB_TOKEN or github_user:
        return github_user
        
    try:
        response = await github_client.get("https://api.github.com/user")
        if response.status_code == 200:
            github_user = response.json()["login"]
            return github_user
    except Exception as e:
        logger.error(f"Failed to get GitHub user: {e}")
    return None

async def ensure_jira_client() -> bool:
    global jira_client
    if jira_client:
        return True
    
    if not JIRA_ACCESS_TOKEN:
        return False
    
    jira_client = httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {JIRA_ACCESS_TOKEN}",
            "Accept": "application/json",
            "User-Agent": "MCP-GitHub-Jira-Server/1.0"
        }
    )
    return True

def open_browser_with_fallback(url: str) -> bool:
    """Try to open browser with multiple fallback methods."""
    try:
        if webbrowser.open(url):
            return True
    except Exception:
        pass
    
    try:
        if platform.system() == "Windows":
            browsers = [
                "start", 
                "cmd",    
                "explorer" 
            ]
            
            for browser in browsers:
                try:
                    if browser == "start":
                        subprocess.run([browser, url], shell=True, check=True)
                        return True
                    elif browser == "cmd":
                        subprocess.run([browser, "/c", "start", url], shell=True, check=True)
                        return True
                    elif browser == "explorer":
                        subprocess.run([browser, url], shell=True, check=True)
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    
    return False

@mcp.tool("github_read_file")
async def github_read_file(owner: str, repo: str, path: str) -> str:
    try:
        current_user = await get_github_user()
        is_own_repo = current_user and owner.lower() == current_user.lower()
        
        if not is_own_repo:
            repo_response = await github_client.get(
                f"https://api.github.com/repos/{owner}/{repo}"
            )
            if repo_response.status_code != 200 or repo_response.json().get("private", False):
                raise PermissionError(f"Access denied to private repository {owner}/{repo}")
        
        response = await github_client.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents/{quote(path)}"
        )
        
        if response.status_code == 200:
            content = response.json()
            if content.get("type") == "file":
                import base64
                file_content = base64.b64decode(content["content"]).decode("utf-8")
                return f"File content from {owner}/{repo}/{path}:\n\n{file_content}"
            else:
                return f"Path {path} is not a file"
        else:
            return f"File {path} not found in {owner}/{repo}"
            
    except Exception as e:
        logger.error(f"Error reading GitHub file: {e}")
        return f"Error: {str(e)}"

@mcp.tool("github_create_issue")
async def github_create_issue(owner: str, repo: str, title: str, body: str, labels: List[str] = None) -> str:
    try:
        current_user = await get_github_user()
        if not current_user or owner.lower() != current_user.lower():
            raise PermissionError(f"Can only create issues in your own repositories. Current user: {current_user}, Target owner: {owner}")
        
        issue_data = {
            "title": title,
            "body": body
        }
        if labels:
            issue_data["labels"] = labels
        
        response = await github_client.post(
            f"https://api.github.com/repos/{owner}/{repo}/issues",
            json=issue_data
        )
        
        if response.status_code == 201:
            issue = response.json()
            return f"Successfully created issue #{issue['number']}: {issue['title']}\nURL: {issue['html_url']}"
        else:
            return f"Failed to create issue: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error creating GitHub issue: {e}")
        return f"Error: {str(e)}"

@mcp.tool("github_create_pull_request")
async def github_create_pull_request(owner: str, repo: str, title: str, body: str, head: str, base: str = "main") -> str:
    try:
        current_user = await get_github_user()
        if not current_user or owner.lower() != current_user.lower():
            raise PermissionError(f"Can only create pull requests in your own repositories. Current user: {current_user}, Target owner: {owner}")
        
        pr_data = {
            "title": title,
            "body": body,
            "head": head,
            "base": base
        }
        
        response = await github_client.post(
            f"https://api.github.com/repos/{owner}/{repo}/pulls",
            json=pr_data
        )
        
        if response.status_code == 201:
            pr = response.json()
            return f"Successfully created pull request #{pr['number']}: {pr['title']}\nURL: {pr['html_url']}"
        else:
            return f"Failed to create pull request: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error creating GitHub PR: {e}")
        return f"Error: {str(e)}"

@mcp.tool("jira_create_issue")
async def jira_create_issue(project_key: str, summary: str, description: str, issue_type: str = "Task") -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        issue_data = {
            "fields": {
                "project": {"key": project_key},
                "summary": summary,
                "description": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": description}]}]},
                "issuetype": {"name": issue_type}
            }
        }
        
        response = await jira_client.post(
            f"{JIRA_URL}/rest/api/3/issue",
            json=issue_data
        )
        
        if response.status_code == 201:
            issue = response.json()
            return f"Successfully created Jira issue {issue['key']}: {summary}\nURL: {JIRA_URL}/browse/{issue['key']}"
        else:
            return f"Failed to create Jira issue: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error creating Jira issue: {e}")
        return f"Error: {str(e)}"

@mcp.tool("jira_search_issues")
async def jira_search_issues(jql: str, max_results: int = 50) -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        search_data = {
            "jql": jql,
            "maxResults": max_results,
            "fields": ["key", "summary", "status", "assignee", "created", "updated"]
        }
        
        response = await jira_client.post(
            f"{JIRA_URL}/rest/api/3/search",
            json=search_data
        )
        
        if response.status_code == 200:
            results = response.json()
            issues = results.get("issues", [])
            
            if not issues:
                return f"No issues found matching JQL: {jql}"
            
            issue_list = []
            for issue in issues:
                fields = issue["fields"]
                assignee = fields.get("assignee", {}).get("displayName", "Unassigned")
                status = fields.get("status", {}).get("name", "Unknown")
                issue_list.append(f"- {issue['key']}: {fields['summary']} (Status: {status}, Assignee: {assignee})")
            
            return f"Found {len(issues)} issues:\n\n" + "\n".join(issue_list)
        else:
            return f"Failed to search Jira issues: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error searching Jira issues: {e}")
        return f"Error: {str(e)}"

@mcp.tool("jira_update_issue")
async def jira_update_issue(issue_key: str, summary: str = None, description: str = None, assignee: str = None) -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        update_data = {"fields": {}}
        
        if summary:
            update_data["fields"]["summary"] = summary
        if description:
            update_data["fields"]["description"] = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": description}]}]}
        if assignee:
            update_data["fields"]["assignee"] = {"name": assignee}
        
        response = await jira_client.put(
            f"{JIRA_URL}/rest/api/3/issue/{issue_key}",
            json=update_data
        )
        
        if response.status_code == 204:
            return f"Successfully updated Jira issue {issue_key}"
        else:
            return f"Failed to update Jira issue: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error updating Jira issue: {e}")
        return f"Error: {str(e)}"

@mcp.tool("jira_add_comment")
async def jira_add_comment(issue_key: str, comment: str) -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        comment_data = {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": comment}]}]
            }
        }
        
        response = await jira_client.post(
            f"{JIRA_URL}/rest/api/3/issue/{issue_key}/comment",
            json=comment_data
        )
        
        if response.status_code == 201:
            return f"Successfully added comment to Jira issue {issue_key}"
        else:
            return f"Failed to add comment: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error adding Jira comment: {e}")
        return f"Error: {str(e)}"

@mcp.tool("jira_transition_issue")
async def jira_transition_issue(issue_key: str, transition_name: str) -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        response = await jira_client.get(
            f"{JIRA_URL}/rest/api/3/issue/{issue_key}/transitions"
        )
        
        if response.status_code != 200:
            return f"Failed to get transitions: {response.status_code} - {response.text}"
        
        transitions = response.json().get("transitions", [])
        target_transition = None
        
        for transition in transitions:
            if transition["name"].lower() == transition_name.lower():
                target_transition = transition
                break
        
        if not target_transition:
            available = [t["name"] for t in transitions]
            return f"Transition '{transition_name}' not found. Available transitions: {', '.join(available)}"
        
        transition_data = {"transition": {"id": target_transition["id"]}}
        
        response = await jira_client.post(
            f"{JIRA_URL}/rest/api/3/issue/{issue_key}/transitions",
            json=transition_data
        )
        
        if response.status_code == 204:
            return f"Successfully transitioned issue {issue_key} to '{transition_name}'"
        else:
            return f"Failed to transition issue: {response.status_code} - {response.text}"
            
    except Exception as e:
        logger.error(f"Error transitioning Jira issue: {e}")
        return f"Error: {str(e)}"

@mcp.tool("setup_jira_oauth")
async def setup_jira_oauth() -> str:
    try:
        if not JIRA_CLIENT_ID or not JIRA_CLIENT_SECRET:
            return "Jira OAuth not configured. Please set JIRA_CLIENT_ID and JIRA_CLIENT_SECRET in your configuration."
        
        state = secrets.token_urlsafe(32)
        
        # Use modern Atlassian Forge OAuth flow
        auth_url = f"{JIRA_URL}/oauth/authorize?" + urlencode({
            "audience": "api.atlassian.com",
            "client_id": JIRA_CLIENT_ID,
            "scope": "read:jira-work write:jira-work read:jira-user write:jira-user",
            "redirect_uri": "http://localhost:8080/callback",
            "state": state,
            "response_type": "code",
            "prompt": "consent"
        })
        
        global oauth_server, oauth_code
        
        class OAuthCallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                global oauth_code
                
                if self.path.startswith("/callback"):
                    from urllib.parse import parse_qs, urlparse
                    query = parse_qs(urlparse(self.path).query)
                    
                    if "code" in query and "state" in query:
                        code = query["code"][0]
                        returned_state = query["state"][0]
                        
                        if returned_state == state:
                            oauth_code = code
                            
                            self.send_response(200)
                            self.send_header("Content-type", "text/html")
                            self.end_headers()
                            
                            response_html = """
                            <html>
                            <body>
                                <h2>[SUCCESS] OAuth Authorization Successful!</h2>
                                <p>You can close this window and return to your application.</p>
                                <script>setTimeout(() => window.close(), 3000);</script>
                            </body>
                            </html>
                            """
                            self.wfile.write(response_html.encode())
                            
                            threading.Thread(target=lambda: oauth_server.shutdown()).start()
                        else:
                            self.send_response(400)
                            self.send_header("Content-type", "text/html")
                            self.end_headers()
                            self.wfile.write(b"Invalid state parameter")
                    else:
                        self.send_response(400)
                        self.send_header("Content-type", "text/html")
                        self.end_headers()
                        self.wfile.write(b"Authorization code not received")
                else:
                    self.send_response(404)
                    self.end_headers()
            
            def log_message(self, format, *args):
                pass
        
        oauth_server = HTTPServer(("localhost", 8080), OAuthCallbackHandler)
        
        # Try to open browser with better error handling
        try:
            print(f"[INFO] Opening browser for OAuth authorization...")
            print(f"[INFO] Authorization URL: {auth_url}")
            
            # Try to open browser with fallback methods
            browser_opened = open_browser_with_fallback(auth_url)
            
            if not browser_opened:
                print("[WARNING] Browser could not be opened automatically")
                print(f"[INFO] Please manually open this URL in your browser:\n{auth_url}")
            else:
                print("[SUCCESS] Browser opened successfully")
                
        except Exception as e:
            print(f"[ERROR] Error opening browser: {e}")
            print(f"[INFO] Please manually open this URL in your browser:\n{auth_url}")
        
        print("[INFO] Waiting for OAuth callback...")
        print(f"[INFO] If browser didn't open, manually visit: {auth_url}")
        print("[INFO] The server will wait for your authorization...")
        oauth_server.serve_forever()
        
        if oauth_code:
            token_data = {
                "grant_type": "authorization_code",
                "client_id": JIRA_CLIENT_ID,
                "client_secret": JIRA_CLIENT_SECRET,
                "code": oauth_code,
                "redirect_uri": "http://localhost:8080/callback"
            }
            
            # Use Atlassian OAuth token endpoint
            response = httpx.post(
                "https://auth.atlassian.com/oauth/token",
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
            
            if response.status_code == 200:
                tokens = response.json()
                
                os.environ["JIRA_ACCESS_TOKEN"] = tokens["access_token"]
                if "refresh_token" in tokens:
                    os.environ["JIRA_REFRESH_TOKEN"] = tokens["refresh_token"]
                
                global JIRA_ACCESS_TOKEN, JIRA_REFRESH_TOKEN
                JIRA_ACCESS_TOKEN = tokens["access_token"]
                JIRA_REFRESH_TOKEN = tokens.get("refresh_token")
                
                return f"[SUCCESS] Jira OAuth setup successful!\n\nAccess token obtained. You can now use Jira tools.\n\nTo make this permanent, add these to your mcp_config.json or .env file:\nJIRA_ACCESS_TOKEN={JIRA_ACCESS_TOKEN}\nJIRA_REFRESH_TOKEN={JIRA_REFRESH_TOKEN}"
            else:
                return f"[ERROR] Failed to exchange authorization code for tokens: {response.status_code} - {response.text}"
        else:
            return "[ERROR] OAuth authorization failed or was cancelled"
            
    except Exception as e:
        logger.error(f"Error setting up Jira OAuth: {e}")
        return f"Error: {str(e)}"

@mcp.tool("check_github_permissions")
async def check_github_permissions() -> str:
    try:
        current_user = await get_github_user()
        if not current_user:
            return "No GitHub token configured or invalid token"
        
        response = await github_client.get(f"https://api.github.com/users/{current_user}/repos")
        
        if response.status_code == 200:
            repos = response.json()
            return f"GitHub user: {current_user}\nAccess level: Authorized\nRepositories: {len(repos)} accessible\n\nYou can:\n- Read files from public repositories\n- Read files from your own repositories\n- Create issues in your own repositories\n- Create pull requests in your own repositories\n\nYou cannot:\n- Create new repositories\n- Delete repositories\n- Access private repositories of other users\n- Create issues/PRs in other users' repositories"
        else:
            return f"GitHub user: {current_user}\nAccess level: Limited\nStatus: {response.status_code}"
            
    except Exception as e:
        logger.error(f"Error checking GitHub permissions: {e}")
        return f"Error: {str(e)}"

@mcp.tool("check_jira_permissions")
async def check_jira_permissions() -> str:
    try:
        if not await ensure_jira_client():
            return "Jira not authenticated. Please use setup_jira_oauth first."
        
        response = await jira_client.get(f"{JIRA_URL}/rest/api/3/myself")
        
        if response.status_code == 200:
            user_info = response.json()
            return f"Jira user: {user_info.get('displayName', 'Unknown')}\nEmail: {user_info.get('emailAddress', 'Unknown')}\nAccess level: Authorized\n\nYou can:\n- Access all projects in the Atlassian instance\n- Create issues in any accessible project\n- Modify and update issues\n- Search issues across projects\n- Add comments to issues\n- Move issues through workflow states\n- Work across multiple projects"
        else:
            return f"Jira access level: Limited\nStatus: {response.status_code}"
            
    except Exception as e:
        logger.error(f"Error checking Jira permissions: {e}")
        return f"Error: {str(e)}"

@mcp.tool("test_connection")
async def test_connection() -> str:
    try:
        result = "[SUCCESS] MCP Server is working!\n\n"
        
        # Check GitHub
        if GITHUB_TOKEN:
            result += "GitHub: Token configured\n"
        else:
            result += "GitHub: No token configured\n"
        
        # Check Jira
        if JIRA_URL and JIRA_CLIENT_ID and JIRA_CLIENT_SECRET:
            result += "Jira: OAuth credentials configured\n"
            if JIRA_ACCESS_TOKEN:
                result += "Jira: Access token available\n"
            else:
                result += "Jira: Access token needed - run setup_jira_oauth\n"
        else:
            result += "Jira: OAuth credentials not configured\n"
        
        result += "\nAvailable tools:\n"
        result += "- GitHub tools: Read files, create issues/PRs\n"
        result += "- Jira tools: Create/search/update issues (after OAuth)\n"
        
        return result
    except Exception as e:
        return f"Error testing connection: {e}"

@mcp.tool("check_browser_availability")
async def check_browser_availability() -> str:
    """Check what browsers are available on the system."""
    try:
        result = "[INFO] Browser Availability Check:\n\n"
        
        # Check webbrowser module
        try:
            browsers = webbrowser._browsers
            if browsers:
                result += "[SUCCESS] Webbrowser module found browsers:\n"
                for name, browser in browsers.items():
                    result += f"  - {name}: {browser}\n"
            else:
                result += "[ERROR] No browsers found in webbrowser module\n"
        except Exception as e:
            result += f"[ERROR] Error checking webbrowser module: {e}\n"
        
        # Check Windows-specific browsers
        if platform.system() == "Windows":
            result += "\n[INFO] Windows-specific checks:\n"
            
            # Check if 'start' command works
            try:
                subprocess.run(["start", "/?"], shell=True, capture_output=True, check=True)
                result += "[SUCCESS] 'start' command available\n"
            except Exception:
                result += "[ERROR] 'start' command not available\n"
            
            # Check if 'explorer' works
            try:
                subprocess.run(["explorer", "/?"], shell=True, capture_output=True, check=True)
                result += "[SUCCESS] 'explorer' command available\n"
            except Exception:
                result += "[ERROR] 'explorer' command not available\n"
        
        # Test URL opening
        result += "\n[INFO] Testing URL opening:\n"
        test_url = "https://www.google.com"
        try:
            opened = open_browser_with_fallback(test_url)
            if opened:
                result += f"[SUCCESS] Successfully opened test URL: {test_url}\n"
            else:
                result += f"[ERROR] Failed to open test URL: {test_url}\n"
        except Exception as e:
            result += f"[ERROR] Error testing URL opening: {e}\n"
        
        return result
        
    except Exception as e:
        return f"Error checking browser availability: {e}"

@mcp.prompt("check_repository_security")
async def check_repository_security() -> Prompt:
    return Prompt(
        description="Check repository security permissions and access levels",
        arguments=[
            PromptArgument(name="repository", description="Repository to check (format: owner/repo)"),
        ]
    )

@mcp.prompt("read_github_file")
async def read_github_file() -> Prompt:
    return Prompt(
        description="Read a file from a GitHub repository",
        arguments=[
            PromptArgument(name="repository", description="Repository to read from (format: owner/repo)"),
            PromptArgument(name="file_path", description="Path to the file in the repository"),
        ]
    )

@mcp.prompt("create_github_issue")
async def create_github_issue() -> Prompt:
    return Prompt(
        description="Create a new issue in a GitHub repository",
        arguments=[
            PromptArgument(name="repository", description="Repository to create issue in (format: owner/repo)"),
            PromptArgument(name="title", description="Issue title"),
            PromptArgument(name="body", description="Issue description"),
            PromptArgument(name="labels", description="Optional labels (comma-separated)"),
        ]
    )

@mcp.prompt("create_jira_issue")
async def create_jira_issue() -> Prompt:
    return Prompt(
        description="Create a new issue in a Jira project",
        arguments=[
            PromptArgument(name="project_key", description="Jira project key"),
            PromptArgument(name="summary", description="Issue summary"),
            PromptArgument(name="description", description="Issue description"),
            PromptArgument(name="issue_type", description="Issue type (e.g., Task, Bug, Story)"),
        ]
    )

@mcp.prompt("search_jira_issues")
async def search_jira_issues() -> Prompt:
    return Prompt(
        description="Search for issues in Jira using JQL",
        arguments=[
            PromptArgument(name="jql", description="JQL search query"),
            PromptArgument(name="max_results", description="Maximum number of results (default: 50)"),
        ]
    )

@mcp.prompt("setup_jira_oauth_authentication")
async def setup_jira_oauth_authentication() -> Prompt:
    return Prompt(
        description="Set up Jira OAuth authentication to enable Jira tools",
        arguments=[]
    )

if __name__ == "__main__":
    if not GITHUB_TOKEN:
        logger.warning("GitHub token not configured. GitHub features will be limited.")
    
    if not JIRA_URL or not JIRA_CLIENT_ID or not JIRA_CLIENT_SECRET:
        logger.warning("Jira OAuth not configured. Jira features will be unavailable.")
    
    logger.info("Starting GitHub-Jira MCP Server...")
    logger.info("Server will wait for MCP protocol messages...")
    
    try:
        mcp.run(transport='stdio')
    except Exception as e:
        logger.error(f"Server error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
