import type { IconProps } from "@opal/types";
const SvgRedmine = ({ size, ...props }: IconProps) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 52 52"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    {...props}
  >
    <circle cx="26" cy="26" r="21" fill="#B32024" />
    <path
      d="M18 36V16h9.2c4.2 0 6.8 2.2 6.8 5.7 0 2.7-1.6 4.6-4.1 5.3L35 36h-5.2l-4.4-8.4H22.6V36H18Zm4.6-12.2h4.3c1.6 0 2.5-.8 2.5-2.1s-.9-2-2.5-2h-4.3v4.1Z"
      fill="#FFFFFF"
    />
  </svg>
);
export default SvgRedmine;
