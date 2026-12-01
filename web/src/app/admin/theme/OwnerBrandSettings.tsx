"use client";

import { useEffect, useMemo, useRef } from "react";
import { useTranslations } from "next-intl";
import { useFormikContext } from "formik";
import { Button, InputImage, InputSwitch, InputTypeIn } from "@opal/components";
import { SvgEdit } from "@opal/icons";
import { FormField } from "@/refresh-components/form/FormField";
import CharacterCount from "@/refresh-components/CharacterCount";
import Text from "@/refresh-components/texts/Text";

export interface OwnerBrandValues {
  show_owner: boolean;
  owner_name: string;
  use_custom_owner_logo: boolean;
}

interface OwnerBrandSettingsProps {
  selectedLogo: File | null;
  setSelectedLogo: (file: File | null) => void;
  logoVersion: number;
  nameLimit: number;
}

export default function OwnerBrandSettings({
  selectedLogo,
  setSelectedLogo,
  logoVersion,
  nameLimit,
}: OwnerBrandSettingsProps) {
  const t = useTranslations("admin.theme.owner");
  const { values, errors, setFieldValue } =
    useFormikContext<OwnerBrandValues>();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const selectedLogoUrl = useMemo(
    () => (selectedLogo ? URL.createObjectURL(selectedLogo) : null),
    [selectedLogo]
  );
  useEffect(
    () => () => {
      if (selectedLogoUrl) URL.revokeObjectURL(selectedLogoUrl);
    },
    [selectedLogoUrl]
  );

  const logoSrc =
    selectedLogoUrl ??
    (values.use_custom_owner_logo
      ? `/api/theme/owner-logo?v=${logoVersion}`
      : undefined);

  function selectLogo(file: File) {
    setSelectedLogo(file);
    setFieldValue("use_custom_owner_logo", true);
  }

  return (
    <div className="flex flex-col gap-4 w-full">
      <input
        type="file"
        ref={fileInputRef}
        accept="image/png,image/jpeg,image/webp"
        className="hidden"
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) selectLogo(file);
          event.target.value = "";
        }}
      />

      <div className="flex items-center justify-between gap-4">
        <div className="flex flex-col">
          <Text mainUiAction text04>
            {t("show.label")}
          </Text>
          <Text secondaryBody text03>
            {t("show.description")}
          </Text>
        </div>
        <InputSwitch
          aria-label={t("show.label")}
          checked={values.show_owner}
          onCheckedChange={(checked) => setFieldValue("show_owner", checked)}
        />
      </div>

      {values.show_owner && (
        <div className="flex gap-10 items-center">
          <FormField
            className="w-full"
            state={errors.owner_name ? "error" : "idle"}
          >
            <FormField.Label
              rightAction={
                <CharacterCount value={values.owner_name} limit={nameLimit} />
              }
            >
              {t("name.label")}
            </FormField.Label>
            <FormField.Control asChild>
              <InputTypeIn
                clearButton
                variant={errors.owner_name ? "error" : undefined}
                value={values.owner_name}
                onChange={(event) =>
                  setFieldValue("owner_name", event.target.value)
                }
              />
            </FormField.Control>
            <FormField.Description>
              {t("name.description")}
            </FormField.Description>
            <FormField.Message messages={{ error: errors.owner_name }} />
          </FormField>

          <FormField state="idle">
            <FormField.Label>{t("logo.label")}</FormField.Label>
            <FormField.Control>
              <InputImage
                src={logoSrc}
                onEdit={() => fileInputRef.current?.click()}
                onDrop={selectLogo}
                onRemove={() => {
                  setSelectedLogo(null);
                  setFieldValue("use_custom_owner_logo", false);
                }}
                showEditOverlay={false}
              />
            </FormField.Control>
            <div className="mt-2 w-full justify-center items-center flex">
              <Button
                prominence="secondary"
                onClick={() => fileInputRef.current?.click()}
                icon={SvgEdit}
              >
                {t("logo.updateButton.label")}
              </Button>
            </div>
          </FormField>
        </div>
      )}
    </div>
  );
}
