"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Button, Card, Code, Tabs, Text } from "@opal/components";
import { SvgKey } from "@opal/icons";
import { Content, Section } from "@opal/layouts";
import { useSettings } from "@/lib/settings/hooks";

const TOKEN_PLACEHOLDER = "<YOUR_TOKEN>";

interface ClientGuide {
  id: string;
  name: string;
  steps: string;
  snippet: string;
}

interface McpConnectGuideProps {
  onCreateToken: () => void;
}

/** Tells a user how to connect an external AI tool to the MCP server. */
export default function McpConnectGuide({
  onCreateToken,
}: McpConnectGuideProps) {
  const t = useTranslations("settings.mcpConnect");
  const { appName, oauth_provider_enabled: oauthEnabled } = useSettings();
  const [serverUrl, setServerUrl] = useState("");

  useEffect(() => {
    setServerUrl(`${window.location.origin}/mcp/`);
  }, []);

  const serverName = "loge";
  const headers = { Authorization: `Bearer ${TOKEN_PLACEHOLDER}` };

  const guides: ClientGuide[] = [
    {
      id: "cursor",
      name: "Cursor",
      steps: t("cursor.steps"),
      snippet: JSON.stringify(
        { mcpServers: { [serverName]: { url: serverUrl, headers } } },
        null,
        2
      ),
    },
    {
      id: "claude-code",
      name: "Claude Code",
      steps: t("claudeCode.steps"),
      snippet: `claude mcp add --transport http --scope user ${serverName} ${serverUrl} --header "Authorization: ${headers.Authorization}"`,
    },
    // Claude connectors sign in with OAuth, so they need the OAuth provider.
    ...(oauthEnabled
      ? [
          {
            id: "claude",
            name: "Claude",
            steps: t("claude.steps"),
            snippet: serverUrl,
          },
        ]
      : []),
    {
      id: "vscode",
      name: "VS Code",
      steps: t("vscode.steps"),
      snippet: JSON.stringify(
        {
          servers: {
            [serverName]: { type: "http", url: serverUrl, headers },
          },
        },
        null,
        2
      ),
    },
    {
      id: "other",
      name: t("other.name"),
      steps: t("other.steps"),
      snippet: `URL: ${serverUrl}\nAuthorization: ${headers.Authorization}`,
    },
  ];

  return (
    <Section gap={3} height="fit" alignItems="stretch">
      <Content
        title={t("title")}
        description={t("description", { appName })}
        sizePreset="main-content"
        variant="section"
        width="full"
      />
      <Card border="solid" rounding={4}>
        <Section gap={3} height="fit" alignItems="stretch">
          <Text font="main-ui-body" color="text-04">
            {t("serverUrl")}
          </Text>
          <Code>{serverUrl}</Code>

          <Section
            flexDirection="row"
            justifyContent="between"
            alignItems="center"
            height="fit"
            gap={2}
            wrap
          >
            <Text font="secondary-body" color="text-03">
              {t("tokenHint")}
            </Text>
            <Button
              prominence="secondary"
              icon={SvgKey}
              onClick={onCreateToken}
            >
              {t("createToken")}
            </Button>
          </Section>

          <Tabs defaultValue="cursor" variant="pill" gap={3}>
            <Tabs.List enableScrollArrows>
              {guides.map((guide) => (
                <Tabs.Trigger key={guide.id} value={guide.id}>
                  {guide.name}
                </Tabs.Trigger>
              ))}
            </Tabs.List>
            {guides.map((guide) => (
              <Tabs.Content key={guide.id} value={guide.id}>
                <Section gap={2} height="fit" alignItems="stretch">
                  <Text font="secondary-body" color="text-03">
                    {guide.steps}
                  </Text>
                  <Code>{guide.snippet}</Code>
                </Section>
              </Tabs.Content>
            ))}
          </Tabs>

          <Text font="secondary-body" color="text-03">
            {t("test", { appName })}
          </Text>
        </Section>
      </Card>
    </Section>
  );
}
