import type { IconProps } from "@opal/types";
const SvgGogs = ({ size, ...props }: IconProps) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 52 52"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    {...props}
  >
    <circle cx="26" cy="26" r="21" fill="#E4524B" />
    <path
      d="M26 12c-7.7 0-14 6.3-14 14s6.3 14 14 14c3.9 0 7.4-1.6 9.9-4.1V25H25v4.5h5.2v3.3c-1.3.9-2.9 1.4-4.2 1.4a8.2 8.2 0 1 1 0-16.4c2.4 0 4.5 1 6 2.7l3.4-3.1A12.9 12.9 0 0 0 26 12Z"
      fill="#FFFFFF"
    />
  </svg>
);
export default SvgGogs;
