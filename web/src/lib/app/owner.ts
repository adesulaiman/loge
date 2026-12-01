"use client";

import { useTranslations } from "next-intl";
import { useSettings } from "@/lib/settings/hooks";

export interface OwnerBrand {
  visible: boolean;
  /** True when the admin set neither a company name nor a company logo. */
  isDefault: boolean;
  name: string | null;
  logoUrl: string | null;
}

/** The company that owns the deployment, as configured in the theme settings. */
export function useOwnerBrand(): OwnerBrand {
  const t = useTranslations("common");
  const { enterprise, ownerLogoUrl, isLoading } = useSettings();
  const customName = enterprise?.owner_name?.trim() || null;
  const isDefault = !customName && !ownerLogoUrl;

  return {
    // Wait for settings so a hidden or replaced owner never flashes.
    visible: !isLoading && enterprise?.show_owner !== false,
    isDefault,
    name: isDefault ? t("owner.label") : customName,
    logoUrl: ownerLogoUrl,
  };
}
