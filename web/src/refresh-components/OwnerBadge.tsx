"use client";

import { useTranslations } from "next-intl";
import Text from "@/refresh-components/texts/Text";
import { useOwnerBrand } from "@/lib/app/owner";

/** Owner of the application: company logo and name. */
export default function OwnerBadge() {
  const t = useTranslations("common");
  const { visible, isDefault, name, logoUrl } = useOwnerBrand();

  if (!visible) return null;

  return (
    <div className="flex flex-col items-center gap-2 mt-8">
      {isDefault ? (
        // The built-in logo has light text, so it sits on a dark tile.
        <div className="rounded-12 bg-black px-4 py-2">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src="/axon-logo.png"
            alt={t("owner.logo.alt")}
            className="h-10 w-auto"
          />
        </div>
      ) : (
        logoUrl && (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={logoUrl}
            alt={name ?? t("owner.logo.alt")}
            className="h-10 w-auto max-w-full object-contain"
          />
        )
      )}
      {name && (
        <Text as="p" secondaryBody text03>
          {name}
        </Text>
      )}
    </div>
  );
}
